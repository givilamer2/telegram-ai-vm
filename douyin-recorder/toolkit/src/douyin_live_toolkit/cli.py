"""命令行入口：采集直播数据 / 生成分析报表。"""

from __future__ import annotations

import logging
import re

import typer
from rich.console import Console
from rich.table import Table

from .analysis.report import LiveAnalyzer
from .config import Settings, resolve_cookie_input
from .pipeline import run_collection
from .storage.db import make_session_factory
from .storage.models import LiveSession

app = typer.Typer(add_completion=False, help="抖音直播数据采集与分析工具")
console = Console()

_LIVE_ID_RE = re.compile(r"live\.douyin\.com/(\d+)")
_FOLLOW_LIVE_ID_RE = re.compile(r"douyin\.com/follow/live/(\d+)")


def _extract_live_id(live_id_or_url: str) -> str:
    if live_id_or_url.isdigit():
        return live_id_or_url
    match = _LIVE_ID_RE.search(live_id_or_url)
    if match:
        return match.group(1)
    match = _FOLLOW_LIVE_ID_RE.search(live_id_or_url)
    if match:
        return match.group(1)
    raise typer.BadParameter("请提供直播间数字ID，或形如 https://live.douyin.com/xxxx 的链接")


@app.command()
def collect(
    live_id: str = typer.Argument(..., help="直播间数字ID 或 https://live.douyin.com/<id> 链接"),
    db_url: str = typer.Option("sqlite:///data/douyin_live.db", help="数据库连接串"),
    record_video: bool = typer.Option(False, "--record-video", help="用 ffmpeg 拉流录制画面+声音 (含连麦/PK 合成画面)"),
    video_dir: str = typer.Option("data/videos", help="视频保存目录"),
    poll_linkmic: bool = typer.Option(False, "--poll-linkmic", help="定时轮询房间信息，推断连麦连接/断开状态"),
    linkmic_interval: float = typer.Option(20.0, help="连麦状态轮询间隔(秒)"),
    cookie: str = typer.Option(
        None,
        "--cookie",
        help="可选：登录Cookie。可传完整Cookie头字符串(name=value; ...)，或 curl/浏览器导出的 Netscape cookies.txt 文件路径。2026年起只有登录会话才能收到礼物消息推送",
    ),
    capture_ws: str | None = typer.Option(
        None, "--capture-ws",
        help="开启 WS raw-dump：未知 method 的原始 protobuf 存到此目录(不带值则默认 data/captures/ws/)。用 'off' 显式关闭。",
    ),
    capture_all: bool = typer.Option(False, "--capture-all", help="连已知 method 也 dump(调试用)"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="打印详细日志"),
):
    """连接直播间，持续采集弹幕/礼物/进场/点赞/人气/PK比分等数据并写入数据库。"""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    capture_dir = None
    if capture_ws is not None and capture_ws != "off":
        capture_dir = capture_ws or "data/captures/ws"
    settings = Settings(
        live_id=_extract_live_id(live_id),
        db_url=db_url,
        record_video=record_video,
        video_dir=video_dir,
        poll_linkmic=poll_linkmic,
        linkmic_poll_interval=linkmic_interval,
        login_cookie=resolve_cookie_input(cookie),
        ws_capture_dir=capture_dir,
        ws_capture_all=capture_all,
    )
    console.print(f"[bold green]开始采集[/] live_id={settings.live_id} -> {db_url}")
    if record_video:
        console.print(f"[bold cyan]视频录制已开启[/] -> {video_dir}")
    if poll_linkmic:
        console.print(f"[bold cyan]连麦状态轮询已开启[/] 间隔={linkmic_interval}s")
    if cookie:
        console.print("[bold yellow]已使用登录Cookie[/]（注意账号风控风险）")
    run_collection(settings)


@app.command()
def sessions(db_url: str = typer.Option("sqlite:///data/douyin_live.db")):
    """列出数据库中已有的采集会话。"""
    session_factory = make_session_factory(db_url)
    with session_factory() as db:
        rows = db.query(LiveSession).order_by(LiveSession.id.desc()).all()

    table = Table(title="采集会话列表")
    for col in ("ID", "live_id", "room_id", "开始时间", "结束时间"):
        table.add_column(col)
    for row in rows:
        table.add_row(str(row.id), row.live_id, row.room_id, str(row.started_at), str(row.ended_at or "-"))
    console.print(table)


@app.command()
def report(
    session_id: int = typer.Option(None, help="不指定则默认取最新一次采集会话"),
    db_url: str = typer.Option("sqlite:///data/douyin_live.db"),
    charts_dir: str = typer.Option("data/charts", help="图表输出目录"),
):
    """对某次采集会话生成统计摘要 + 图表 (弹幕趋势/人气曲线/打赏榜)。"""
    analyzer = LiveAnalyzer(db_url, session_id=session_id)
    summary = analyzer.summary()

    table = Table(title=f"采集会话 #{analyzer.session_id} 数据摘要")
    table.add_column("指标")
    table.add_column("数值")
    for key, value in summary.items():
        table.add_row(key, str(value))
    console.print(table)

    words = analyzer.top_chat_words(20)
    if words:
        word_table = Table(title="弹幕高频词 Top20")
        word_table.add_column("词")
        word_table.add_column("次数")
        for word, count in words:
            word_table.add_row(word, str(count))
        console.print(word_table)

    board = analyzer.gift_leaderboard(10)
    if not board.empty:
        gift_table = Table(title="打赏榜 Top10")
        gift_table.add_column("用户")
        gift_table.add_column("钻石总价值")
        for _, row in board.iterrows():
            gift_table.add_row(str(row["user_name"]), str(int(row["value"])))
        console.print(gift_table)

    paths = analyzer.save_charts(charts_dir)
    for path in paths:
        console.print(f"[bold cyan]图表已保存:[/] {path}")


@app.command()
def web(
    host: str = typer.Option("127.0.0.1", help="监听地址"),
    port: int = typer.Option(8521, help="监听端口"),
    reload: bool = typer.Option(False, help="开发模式：代码变更自动重启"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="打印详细日志"),
):
    """启动 Web 后端 (FastAPI)，配合 frontend/ 下的 React 页面使用。"""
    import uvicorn

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    console.print(f"[bold green]启动 Web 服务[/] http://{host}:{port}")
    uvicorn.run("douyin_live_toolkit.webapi.app:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
