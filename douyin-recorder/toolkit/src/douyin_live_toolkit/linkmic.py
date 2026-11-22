"""定时轮询直播间信息接口，通过 linker_map 变化推断连麦连接/断开。

抖音的连麦(音视频)状态没有已知的公开逆向 WebSocket 消息结构，但
`webcast/room/web/enter` 接口返回的 `linker_map` / `linker_detail` 字段能反映
"当前"是否有其他房间/嘉宾连麦。本模块通过定时轮询该接口、对比 linker_map 里
除自己以外的 room_id 集合变化，得到连接/断开事件——精度取决于轮询间隔，
不是逐条消息级别的实时事件。
"""

from __future__ import annotations

import json
import logging
import threading

from .room import DouyinRoomResolver
from .storage.recorder import LiveRecorder

logger = logging.getLogger(__name__)


class LinkmicPoller:
    def __init__(self, resolver: DouyinRoomResolver, recorder: LiveRecorder, interval: float = 20.0):
        self.resolver = resolver
        self.recorder = recorder
        self.interval = interval
        self._stop = threading.Event()
        self._last_partner_ids: set[str] = set()
        self._own_room_id = str(resolver.room_id)

    def _poll_once(self) -> None:
        info = self.resolver.fetch_room_info()
        linker_map: dict = info.get("linker_map") or {}
        own_room_id = self._own_room_id
        partner_ids = {str(v) for v in linker_map.values() if str(v) != own_room_id}
        linker_detail = info.get("linker_detail") or {}
        enable_flag = linker_detail.get("enable_audience_linkmic")

        self.recorder.record_linkmic_snapshot(
            linker_map_json=json.dumps(linker_map, ensure_ascii=False),
            partner_room_ids=",".join(sorted(partner_ids)) or None,
            enable_audience_linkmic=int(enable_flag) if enable_flag is not None else None,
        )

        for rid in partner_ids - self._last_partner_ids:
            logger.info("[连麦] 检测到新连接: partner_room_id=%s", rid)
            self.recorder.record_linkmic_transition(event_type="connect", partner_room_id=rid)
        for rid in self._last_partner_ids - partner_ids:
            logger.info("[连麦] 检测到断开: partner_room_id=%s", rid)
            self.recorder.record_linkmic_transition(event_type="disconnect", partner_room_id=rid)

        self._last_partner_ids = partner_ids

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception:
                logger.exception("轮询连麦状态失败")
            self._stop.wait(self.interval)

    def start_in_thread(self) -> threading.Thread:
        thread = threading.Thread(target=self.run_forever, daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
