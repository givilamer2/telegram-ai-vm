"""生成抖音接口/WebSocket所需的反爬签名参数。

signature / a_bogus 的具体算法来自逆向工程，本模块通过内嵌 V8 引擎
(py_mini_racer) 执行 vendor 目录下的 sign.js / a_bogus.js 来计算，
避免依赖系统 Node.js。算法来源见 vendor/douyinlivewebfetcher (AGPL-3.0)。
"""

from __future__ import annotations

import hashlib
import random
import string
import time
import urllib.parse
from functools import lru_cache

from py_mini_racer import MiniRacer

from .config import A_BOGUS_JS_PATH, SIGN_JS_PATH

_SIGNATURE_PARAM_ORDER = [
    "live_id",
    "aid",
    "version_code",
    "webcast_sdk_version",
    "room_id",
    "sub_room_id",
    "sub_channel_id",
    "did_rule",
    "user_unique_id",
    "device_platform",
    "device_type",
    "ac",
    "identity",
]


@lru_cache(maxsize=2)
def _load_js_context(js_path: str) -> MiniRacer:
    ctx = MiniRacer()
    with open(js_path, encoding="utf-8") as f:
        ctx.eval(f.read())
    return ctx


def generate_ms_token(length: int = 182) -> str:
    """生成请求 cookie 中的 msToken 字段（随机字符串，非真实校验值）。"""
    alphabet = string.ascii_letters + string.digits + "-_"
    return "".join(random.choice(alphabet) for _ in range(length))


def generate_ws_signature(wss_url: str) -> str:
    """为 WebSocket 连接地址计算 signature 查询参数。"""
    wss_params = urllib.parse.urlparse(wss_url).query.split("&")
    wss_map = {kv.split("=")[0]: kv.split("=")[-1] for kv in wss_params if kv}
    ordered = [f"{key}={wss_map.get(key, '')}" for key in _SIGNATURE_PARAM_ORDER]
    md5_param = hashlib.md5(",".join(ordered).encode()).hexdigest()

    ctx = _load_js_context(str(SIGN_JS_PATH))
    return ctx.call("get_sign", md5_param)


def generate_a_bogus(url_params: dict[str, str], user_agent: str) -> str:
    """为普通 REST 接口请求计算 a_bogus 查询参数。"""
    query = urllib.parse.urlencode(url_params)
    ctx = _load_js_context(str(A_BOGUS_JS_PATH))
    return ctx.call("get_ab", query, user_agent)


def compute_ac_signature(site: str, nonce: str, user_agent: str, timestamp: int | None = None) -> str:
    """纯 Python 实现的 __ac_signature 算法（无需 JS 引擎）。"""
    timestamp = timestamp if timestamp is not None else int(time.time())

    def hash_a(s: str, iv: int) -> int:
        k = iv
        for ch in s:
            k = ((k ^ ord(ch)) * 65599) & 0xFFFFFFFF
        return k

    def hash_c(s: str, iv: int) -> int:
        k = iv
        for ch in s:
            k = (k * 65599 + ord(ch)) & 0xFFFFFFFF
        return k

    def to_char(code: int) -> str:
        if code < 26:
            return chr(code + 65)
        if code < 52:
            return chr(code + 71)
        if code < 62:
            return chr(code - 4)
        return chr(code - 17)

    def encode4(value: int) -> str:
        return "".join(to_char((value >> shift) & 63) for shift in range(24, -1, -6))

    sign_head = "_02B4Z6wo00f01"
    time_str = str(timestamp)

    a = hash_a(site, hash_a(time_str, 0)) % 65521
    bin_str = bin(timestamp ^ (a * 65521))[2:].zfill(32)
    b = int("10000000110000" + bin_str, 2)

    d = encode4(b >> 2)
    e = (b // 4294967296) & 0xFFFFFFFF
    f = encode4((b << 28) | (e >> 4))
    g = 582085784 ^ b
    h = encode4((e << 26) | (g >> 6))
    i = to_char(g & 63)

    c = hash_a(str(b), 0)
    j = ((hash_a(user_agent, c) % 65521) << 16) | (hash_a(nonce, c) % 65521)
    k = encode4(j >> 2)
    l = encode4((j << 28) | ((524576 ^ b) >> 4))
    m = encode4(a)

    body = sign_head + d + f + h + i + k + l + m
    checksum = hex(hash_c(body, 0))[2:][-2:].zfill(2)
    return body + checksum
