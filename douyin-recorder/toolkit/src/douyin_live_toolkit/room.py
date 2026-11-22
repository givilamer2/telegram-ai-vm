"""解析直播间 room_id / ttwid，供 WebSocket 连接使用。"""

from __future__ import annotations

import logging
import re
import time

import requests
from urllib3.util.url import parse_url

from .config import DEFAULT_USER_AGENT

logger = logging.getLogger(__name__)

_ROOM_ID_RE = re.compile(r'roomId\\":\\"(\d+)\\"')

ROOM_ENTER_URL = "https://live.douyin.com/webcast/room/web/enter/"


class RoomResolveError(RuntimeError):
    """无法从直播间页面解析出必要信息时抛出。"""


class DouyinRoomResolver:
    """输入直播间数字ID (live_id)，解析出 room_id 与 ttwid。"""

    LIVE_URL = "https://live.douyin.com/"

    def __init__(self, live_id: str, user_agent: str = DEFAULT_USER_AGENT, session: requests.Session | None = None):
        self.live_id = live_id
        self.user_agent = user_agent
        self.session = session or requests.Session()
        self._ttwid: str | None = None
        self._room_id: str | None = None
        self._ac_nonce: str | None = None
        self._ac_signature: str | None = None

    @property
    def ttwid(self) -> str:
        if self._ttwid:
            return self._ttwid
        resp = self.session.get(self.LIVE_URL, headers={"User-Agent": self.user_agent}, timeout=10)
        resp.raise_for_status()
        ttwid = resp.cookies.get("ttwid")
        if not ttwid:
            raise RoomResolveError("响应中没有 ttwid cookie，可能被风控或页面结构已变化")
        self._ttwid = ttwid
        return ttwid

    @property
    def ac_nonce(self) -> str:
        if self._ac_nonce:
            return self._ac_nonce
        nonce, _ = self._ac_nonce_and_signature()
        return nonce

    @property
    def ac_signature(self) -> str:
        if self._ac_signature:
            return self._ac_signature
        _, signature = self._ac_nonce_and_signature()
        return signature

    @property
    def room_id(self) -> str:
        if self._room_id:
            return self._room_id
        from .signer import generate_ms_token

        nonce, signature = self._ac_nonce_and_signature()
        url = self.LIVE_URL + self.live_id
        headers = {
            "User-Agent": self.user_agent,
            "cookie": f"ttwid={self.ttwid}&msToken={generate_ms_token()}; __ac_nonce={nonce}; __ac_signature={signature}",
        }
        resp = self.session.get(url, headers=headers, timeout=10)
        resp.raise_for_status()
        match = _ROOM_ID_RE.search(resp.text)
        if not match:
            raise RoomResolveError("解析 roomId 失败：页面结构可能已变化，或该 live_id 不存在/未开播")
        self._room_id = match.group(1)
        return self._room_id

    def _ac_nonce_and_signature(self) -> tuple[str, str]:
        """获取 __ac_nonce / __ac_signature；服务器不是每次请求都下发新 nonce，成功一次后缓存复用。"""
        from .signer import compute_ac_signature

        if self._ac_nonce and self._ac_signature:
            return self._ac_nonce, self._ac_signature

        resp = self.session.get("https://www.douyin.com/", headers={"User-Agent": self.user_agent}, timeout=10)
        nonce = resp.cookies.get("__ac_nonce")
        if not nonce:
            raise RoomResolveError("无法获取 __ac_nonce")
        signature = compute_ac_signature("www.douyin.com", nonce, self.user_agent)
        self.session.cookies.set("__ac_signature", signature)
        self._ac_nonce, self._ac_signature = nonce, signature
        return nonce, signature

    def fetch_room_info(self, max_attempts: int = 6, timeout: int = 10) -> dict:
        """调用 webcast/room/web/enter 接口，返回房间详情 (含 stream_url / linker_map / stats 等)。

        该接口需要 a_bogus 签名，逆向实现成功率不是 100%，失败会自动重试。
        """
        from .signer import generate_a_bogus, generate_ms_token

        nonce, signature = self._ac_nonce_and_signature()
        last_error: Exception | None = None

        for _attempt in range(max_attempts):
            ms_token = generate_ms_token()
            base_url = (
                f"{ROOM_ENTER_URL}?aid=6383&app_name=douyin_web&live_id=1&device_platform=web"
                "&language=zh-CN&enter_from=page_refresh&cookie_enabled=true&screen_width=5120"
                "&screen_height=1440&browser_language=zh-CN&browser_platform=Win32"
                "&browser_name=Edge&browser_version=140.0.0.0"
                f"&web_rid={self.live_id}&room_id_str={self.room_id}"
                f"&enter_source=&is_need_double_stream=false&insert_task_id=&live_reason=&msToken={ms_token}"
            )
            query = parse_url(base_url).query
            params = {kv.split("=")[0]: kv.split("=")[-1] for kv in query.split("&")}
            a_bogus = generate_a_bogus(params, self.user_agent)
            url = f"{base_url}&a_bogus={a_bogus}"

            headers = {
                "User-Agent": self.user_agent,
                "Referer": f"https://live.douyin.com/{self.live_id}",
                "Cookie": f"ttwid={self.ttwid};__ac_nonce={nonce};__ac_signature={signature}",
            }
            resp = self.session.get(url, headers=headers, timeout=timeout)
            try:
                rows = resp.json()["data"]["data"]
            except Exception as exc:  # noqa: BLE001 - 需要覆盖 JSON/KeyError 等多种失败
                last_error = exc
                time.sleep(0.5)
                continue
            if not rows:
                last_error = RoomResolveError("room enter 接口返回空数据")
                time.sleep(0.5)
                continue
            return rows[0]

        raise RoomResolveError(f"获取房间详情失败 (已重试 {max_attempts} 次): {last_error}")
