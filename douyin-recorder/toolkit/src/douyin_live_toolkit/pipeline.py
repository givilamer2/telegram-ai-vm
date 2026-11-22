"""串联 房间解析 -> WebSocket采集 -> (可选)视频录制 -> (可选)连麦轮询 -> 落库 的主流程。

`LiveCollectionSession` 支持非阻塞启动/停止 (供 web 后台管理多个并发采集任务)；
`run_collection` 是给 CLI 用的阻塞式便捷封装。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .config import Settings
from .dispatcher import MessageDispatcher
from .linkmic import LinkmicPoller
from .room import DouyinRoomResolver
from .storage.db import make_session_factory
from .storage.recorder import LiveRecorder
from .video import VideoRecorder, pick_flv_url
from .ws_client import LiveWebSocketClient

logger = logging.getLogger(__name__)


class LiveCollectionSession:
    """一次采集任务的完整生命周期：解析房间 -> 连接 -> (可选)录制/轮询 -> 落库。"""

    def __init__(self, settings: Settings, on_event: Callable[[str, dict], None] | None = None):
        self.settings = settings
        self.on_event = on_event

        self.resolver: DouyinRoomResolver | None = None
        self.room_id: str | None = None
        self.recorder: LiveRecorder | None = None
        self.dispatcher: MessageDispatcher | None = None
        self.client: LiveWebSocketClient | None = None
        self.video_recorder: VideoRecorder | None = None
        self.linkmic_poller: LinkmicPoller | None = None

        self._db_session = None
        self._thread: threading.Thread | None = None
        self._prepared = False
        self._cleanup_lock = threading.Lock()
        self._cleaned_up = False
        self.finished_at: float | None = None
        self.error: str | None = None

    def prepare(self) -> str:
        """解析房间、建库、准备好各组件 (可能抛异常：房间解析失败等)。返回 room_id。"""
        session_factory = make_session_factory(self.settings.db_url)
        self._db_session = session_factory()

        self.resolver = DouyinRoomResolver(self.settings.live_id, self.settings.user_agent)
        self.room_id = self.resolver.room_id
        logger.info("直播间解析成功: live_id=%s room_id=%s", self.settings.live_id, self.room_id)

        # fetch_room_info 需要走 a_bogus 签名 + 重试，开销大；无论是否录制视频都只取一次，
        # 同时用来取房间标题/主播名和(可选)视频拉流地址。
        room_info: dict | None = None
        try:
            room_info = self.resolver.fetch_room_info()
        except Exception:
            logger.exception("获取房间信息失败，继续采集")
        else:
            if room_info:
                import json, pathlib
                dump_path = pathlib.Path("data/captures/http/room_info_dump.json")
                dump_path.parent.mkdir(parents=True, exist_ok=True)
                dump_path.write_text(json.dumps(room_info, ensure_ascii=False), encoding="utf-8")
                logger.info("room_info 原始 JSON 已 dump 到 %s", dump_path)
        room_title = (room_info or {}).get("room_title") or (room_info or {}).get("title")
        anchor_nickname = ((room_info or {}).get("anchor") or {}).get("nickname") or (
            (room_info or {}).get("owner") or {}
        ).get("nickname")

        self.recorder = LiveRecorder.start_session(
            self._db_session,
            self.settings.live_id,
            self.room_id,
            room_title=room_title,
            anchor_nickname=anchor_nickname,
            batch_size=self.settings.db_batch_size,
            flush_interval=self.settings.db_flush_interval,
        )
        self.dispatcher = MessageDispatcher(
            self.recorder,
            on_event=self.on_event,
            ws_capture_dir=self.settings.ws_capture_dir,
            ws_capture_all=self.settings.ws_capture_all,
            ws_capture_max_per_method=self.settings.ws_capture_max_per_method,
        )
        self.client = LiveWebSocketClient(self.settings, self.dispatcher, resolver=self.resolver)

        if self.settings.record_video:
            try:
                if room_info is None:
                    room_info = self.resolver.fetch_room_info()
                flv_url = pick_flv_url(room_info)
                out_path = Path(self.settings.video_dir) / (
                    f"{self.settings.live_id}_{self.room_id}_{int(time.time())}.mp4"
                )
                self.video_recorder = VideoRecorder(flv_url, out_path)
                self.video_recorder.start()
                self.recorder.set_video_path(str(out_path))
            except Exception:
                logger.exception("启动视频录制失败，跳过视频录制")

        if self.settings.poll_linkmic:
            self.linkmic_poller = LinkmicPoller(
                self.resolver, self.recorder, interval=self.settings.linkmic_poll_interval
            )
            self.linkmic_poller.start_in_thread()

        self._prepared = True
        return self.room_id

    def run(self) -> None:
        """阻塞运行 WebSocket 采集循环，直到 stop() 被调用或直播结束。"""
        if not self._prepared:
            self.prepare()
        try:
            self.client.run_forever()
        except Exception:
            logger.exception("采集过程中出现异常")
            self.error = "采集过程中出现异常，详见日志"
        finally:
            self._cleanup()

    def start_in_thread(self) -> threading.Thread:
        """非阻塞方式启动：先同步 prepare() (暴露房间解析失败)，再把 run_forever 丢进后台线程。

        如果调用方已经手动调用过 prepare() (例如 job_manager 想在注册任务前
        提前暴露房间解析失败)，这里不会重复 prepare，否则会创建出两条
        LiveSession 记录且真正采集的数据只会写入后一条，前一条变成没人用的空壳。
        """
        if not self._prepared:
            self.prepare()
        thread = threading.Thread(target=self._run_in_thread, daemon=True)
        self._thread = thread
        thread.start()
        return thread

    def _run_in_thread(self) -> None:
        try:
            self.client.run_forever()
        except Exception:
            logger.exception("采集过程中出现异常")
            self.error = "采集过程中出现异常，详见日志"
        finally:
            self._cleanup()

    def stop(self) -> None:
        if self.client is not None:
            self.client.stop()

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def wait(self, timeout: float | None = None) -> bool:
        if self._thread is None:
            return True
        self._thread.join(timeout=timeout)
        return not self._thread.is_alive()

    def _cleanup(self) -> None:
        with self._cleanup_lock:
            if self._cleaned_up:
                return
            self._cleaned_up = True
            if self.linkmic_poller is not None:
                self.linkmic_poller.stop()
            if self.video_recorder is not None:
                self.video_recorder.stop()
            if self.recorder is not None:
                self.recorder.end_session()
            if self._db_session is not None:
                self._db_session.close()
            self.finished_at = time.time()
            if self.recorder is not None:
                logger.info("采集会话已结束: session_id=%s", self.recorder.live_session.id)


def run_collection(settings: Settings) -> None:
    """CLI 用的阻塞式采集入口：运行到直播结束或 Ctrl+C。"""
    session = LiveCollectionSession(settings)
    session.prepare()
    try:
        session.client.run_forever()
    except KeyboardInterrupt:
        logger.info("收到中断信号，停止采集")
        session.stop()
    finally:
        session._cleanup()
