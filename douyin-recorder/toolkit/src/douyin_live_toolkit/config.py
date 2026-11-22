from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from http.cookiejar import LoadError, MozillaCookieJar
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
VENDOR_DIR = PACKAGE_DIR / "vendor" / "douyinlivewebfetcher"

SIGN_JS_PATH = VENDOR_DIR / "sign.js"
A_BOGUS_JS_PATH = VENDOR_DIR / "a_bogus.js"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def resolve_cookie_input(raw: str | None) -> str | None:
    """把 --cookie 入参统一成 HTTP Cookie 请求头字符串 (name=value; name=value; ...)。

    支持两种输入：
    - 直接的 Cookie 头字符串：原样返回。
    - Netscape cookie 文件路径 (curl/浏览器导出的 cookies.txt)：解析后拼成 Cookie 头，
      自动剔除已过期 cookie (expiry=0 的会话 cookie 保留)。
    """
    if not raw:
        return None
    if not os.path.isfile(raw):
        return raw
    jar = MozillaCookieJar(raw)
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except LoadError as exc:
        raise ValueError(f"无法解析 cookie 文件 {raw}: {exc}") from exc
    now = time.time()
    pairs: list[str] = []
    for cookie in jar:
        # expires 为 None/0 视为会话 cookie 保留；正数且小于当前时间则已过期剔除
        if cookie.expires and cookie.expires < now:
            continue
        pairs.append(f"{cookie.name}={cookie.value}")
    if not pairs:
        raise ValueError(f"cookie 文件 {raw} 中没有可用 cookie (可能全部已过期)")
    return "; ".join(pairs)


@dataclass(slots=True)
class Settings:
    """采集任务的运行配置。"""

    live_id: str
    """直播间数字ID，来自 https://live.douyin.com/<live_id>"""

    db_url: str = "sqlite:///data/douyin_live.db"
    user_agent: str = DEFAULT_USER_AGENT
    heartbeat_interval: float = 5.0
    reconnect_delay: float = 5.0
    max_reconnect_attempts: int | None = None
    """None 表示无限重连"""

    db_batch_size: int = 100
    db_flush_interval: float = 0.5
    """采集事件批量落库阈值：达到条数或时间间隔任一条件即提交。"""

    record_video: bool = False
    """是否用 ffmpeg 拉流录制画面+声音 (含连麦/PK 合成画面)"""
    video_dir: str = "data/videos"

    poll_linkmic: bool = False
    """是否定时轮询房间信息接口，推断连麦连接/断开状态"""
    linkmic_poll_interval: float = 20.0

    login_cookie: str | None = field(default=None, repr=False)
    """可选：从浏览器登录态复制的完整 Cookie 字符串。

    2026年起抖音只把礼物消息(WebcastGiftMessage)推给已登录会话，匿名 ttwid
    连接收不到任何礼物推送 (弹幕/进场/点赞等不受影响)。填了这个字段就用它
    替代自动获取的匿名 ttwid 去连接 WebSocket。

    这是你自己账号的登录凭证，请自行承担泄露/风控风险，同时监听的直播间数量
    不宜过多。repr=False 避免它意外被打进日志/异常信息里。"""

    ws_capture_dir: str | None = None
    """开启后，未知 method（或 capture_all 时全部 method）的原始 protobuf 字节会 dump 到此目录，供离线分析。None=关闭。"""
    ws_capture_all: bool = False
    """True 时连已知 method 也 dump（调试用）。"""
    ws_capture_max_per_method: int = 50
    """每种 method 最多 dump 的样本文件数，避免高频消息撑爆磁盘。"""
