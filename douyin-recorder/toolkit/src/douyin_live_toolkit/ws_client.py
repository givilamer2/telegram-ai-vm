"""连接抖音直播间 WebSocket，接收并分发弹幕/礼物等实时消息。"""

from __future__ import annotations

import gzip
import logging
import random
import re
import threading
import time

import websocket

from .config import Settings
from .dispatcher import MessageDispatcher
from .room import DouyinRoomResolver
from .signer import generate_ws_signature
from .vendor.douyinlivewebfetcher.douyin_pb import PushFrame, Response

logger = logging.getLogger(__name__)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_cookie_header(value: str) -> str:
    if not value:
        return value
    return _CONTROL_RE.sub("", value)


def _build_ws_headers(settings: Settings, resolver: DouyinRoomResolver) -> dict[str, str]:
    """连接用的请求头。

    - 基础 cookies (ttwid / __ac_nonce / __ac_signature) 来自 resolver，
      保证 WebSocket 握手通过身份校验。
    - 如果提供了 login_cookie，合并到基础 cookies 之上（能收到礼物推送等登录态数据）。
    """
    base = f"ttwid={resolver.ttwid};__ac_nonce={resolver.ac_nonce};__ac_signature={resolver.ac_signature}"
    cookie = f"{base};{settings.login_cookie}" if settings.login_cookie else base
    return {
        "cookie": _sanitize_cookie_header(cookie),
        "user-agent": settings.user_agent,
    }


def _build_wss_url(room_id: str, user_unique_id: str) -> str:
    now_ms = int(time.time() * 1000)
    return (
        "wss://webcast100-ws-web-lq.douyin.com/webcast/im/push/v2/?app_name=douyin_web"
        "&version_code=180800&webcast_sdk_version=1.0.14-beta.0"
        "&update_version_code=1.0.14-beta.0&compress=gzip&device_platform=web&cookie_enabled=true"
        "&screen_width=1536&screen_height=864&browser_language=zh-CN&browser_platform=Win32"
        "&browser_name=Mozilla"
        "&browser_version=5.0%20(Windows%20NT%2010.0;%20Win64;%20x64)%20AppleWebKit/537.36%20(KHTML,"
        "%20like%20Gecko)%20Chrome/126.0.0.0%20Safari/537.36"
        "&browser_online=true&tz_name=Asia/Shanghai"
        f"&cursor=d-1_u-1_fh-7392091211001140287_t-{now_ms}_r-1"
        f"&internal_ext=internal_src:dim|wss_push_room_id:{room_id}|wss_push_did:{user_unique_id}"
        f"|first_req_ms:{now_ms}|fetch_time:{now_ms}|seq:1|wss_info:0-{now_ms}-0-0"
        f"&host=https://live.douyin.com&aid=6383&live_id=1&did_rule=3&endpoint=live_pc&support_wrds=1"
        f"&user_unique_id={user_unique_id}&im_path=/webcast/im/fetch/&identity=audience"
        f"&need_persist_msg_count=15&insert_task_id=&live_reason=&room_id={room_id}&heartbeatDuration=0"
    )


class LiveWebSocketClient:
    """单个直播间的 WebSocket 采集连接，包含心跳/ack/断线重连。"""

    def __init__(self, settings: Settings, dispatcher: MessageDispatcher, resolver: DouyinRoomResolver | None = None):
        self.settings = settings
        self.dispatcher = dispatcher
        self.resolver = resolver or DouyinRoomResolver(settings.live_id, settings.user_agent)
        self._ws: websocket.WebSocketApp | None = None
        self._stop = threading.Event()
        self.connection_state = "connecting"
        self.reconnect_count = 0
        self.last_connected_at: float | None = None
        self.last_message_at: float | None = None
        self.last_error: str | None = None

    def stop(self) -> None:
        self._stop.set()
        self.connection_state = "stopped"
        if self._ws is not None:
            self._ws.close()

    def run_forever(self) -> None:
        """阻塞运行，直到 stop() 被调用或达到最大重连次数。"""
        attempts = 0
        while not self._stop.is_set():
            try:
                self._connect_once()
            except Exception as exc:
                self.last_error = str(exc)
                self.connection_state = "error"
                logger.exception("WebSocket 连接异常")
            if self.dispatcher.live_ended or self._stop.is_set():
                break
            attempts += 1
            self.reconnect_count = attempts
            if self.settings.max_reconnect_attempts and attempts >= self.settings.max_reconnect_attempts:
                logger.warning("达到最大重连次数 (%s)，停止采集", self.settings.max_reconnect_attempts)
                self.connection_state = "error"
                break
            self.connection_state = "reconnecting"
            logger.info("将在 %.1f 秒后重连 (第 %s 次)", self.settings.reconnect_delay, attempts)
            self._stop.wait(self.settings.reconnect_delay)
        if self.dispatcher.live_ended:
            self.connection_state = "ended"
        elif self._stop.is_set():
            self.connection_state = "stopped"

    def _connect_once(self) -> None:
        room_id = self.resolver.room_id
        user_unique_id = str(random.randint(7_000_000_000_000_000_000, 7_999_999_999_999_999_999))

        wss = _build_wss_url(room_id, user_unique_id)
        signature = generate_ws_signature(wss)
        wss = f"{wss}&signature={signature}"

        headers = _build_ws_headers(self.settings, self.resolver)

        self._ws = websocket.WebSocketApp(
            wss,
            header=headers,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._ws.run_forever()

    def _send_heartbeat(self) -> None:
        while not self._stop.is_set():
            try:
                heartbeat = PushFrame(payload_type="hb").SerializeToString()
                self._ws.send(heartbeat, websocket.ABNF.OPCODE_PING)
            except Exception:
                break
            time.sleep(self.settings.heartbeat_interval)

    def _on_open(self, ws: websocket.WebSocketApp) -> None:
        logger.info("WebSocket 连接成功 (live_id=%s)", self.settings.live_id)
        self.connection_state = "connected"
        self.last_connected_at = time.time()
        self.last_error = None
        threading.Thread(target=self._send_heartbeat, daemon=True).start()

    def _on_message(self, ws: websocket.WebSocketApp, message: bytes) -> None:
        self.last_message_at = time.time()
        try:
            package = PushFrame().parse(message)
            response = Response().parse(gzip.decompress(package.payload))
        except Exception:
            logger.exception("解析 protobuf 消息失败，跳过该消息")
            return

        if response.need_ack:
            ack = PushFrame(
                log_id=package.log_id,
                payload_type="ack",
                payload=response.internal_ext.encode("utf-8"),
            ).SerializeToString()
            ws.send(ack, websocket.ABNF.OPCODE_BINARY)

        for msg in response.messages_list:
            self.dispatcher.dispatch(msg.method, msg.payload)

    def _on_error(self, ws: websocket.WebSocketApp, error) -> None:
        self.connection_state = "error"
        self.last_error = str(error)
        logger.error("WebSocket error: %s", error)

    def _on_close(self, ws: websocket.WebSocketApp, *args) -> None:
        if not self._stop.is_set() and not self.dispatcher.live_ended:
            self.connection_state = "disconnected"
        logger.info("WebSocket connection closed.")
