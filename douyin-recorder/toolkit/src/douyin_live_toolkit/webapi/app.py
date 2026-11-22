"""FastAPI 后端：启动/停止采集任务、查询历史会话分析数据、WebSocket 实时事件流。

只提供 JSON API + WebSocket，前端是独立的 React (Vite) 项目，见仓库根目录 frontend/。
"""

from __future__ import annotations

import asyncio
import logging
import queue
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from ..analysis.report import LiveAnalyzer
from ..config import Settings, resolve_cookie_input
from ..room import DouyinRoomResolver, RoomResolveError
from ..storage.db import make_session_factory
from ..storage.models import LiveSession
from ..video import pick_flv_url
from .job_manager import DuplicateJobError, EventBroker, JobInfo, job_manager
from .serialize import df_records

logger = logging.getLogger(__name__)

DEFAULT_DB_URL = "sqlite:///data/douyin_live.db"
DEFAULT_VIDEO_DIR = Path("data/videos")
FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"


def _repair_stale_sessions() -> int:
    """服务启动时关闭上次异常退出遗留的未结束会话。"""
    session_factory = make_session_factory(DEFAULT_DB_URL)
    with session_factory() as db:
        rows = db.query(LiveSession).filter(LiveSession.ended_at.is_(None)).all()
        if not rows:
            return 0
        ended_at = datetime.now(UTC).replace(tzinfo=None)
        for row in rows:
            row.ended_at = ended_at
        db.commit()
        return len(rows)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    repaired = _repair_stale_sessions()
    if repaired:
        logger.warning("已关闭 %s 条异常未结束的历史会话", repaired)
    try:
        yield
    finally:
        await asyncio.to_thread(job_manager.stop_all)


app = FastAPI(title="douyin-live-toolkit", lifespan=_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class StartJobRequest(BaseModel):
    live_id: str
    record_video: bool = False
    poll_linkmic: bool = False
    linkmic_interval: float = 20.0
    cookie: str | None = None
    capture_ws: str | None = None
    capture_all: bool = False


def _extract_live_id(raw: str) -> str:
    import re

    raw = raw.strip()
    if raw.isdigit():
        return raw
    match = re.search(r"live\.douyin\.com/(\d+)", raw)
    if match:
        return match.group(1)
    match = re.search(r"douyin\.com/follow/live/(\d+)", raw)
    if match:
        return match.group(1)
    raise HTTPException(status_code=400, detail="请提供直播间数字ID，或形如 https://live.douyin.com/xxxx 的链接")


def _video_url(video_path: str | None) -> str | None:
    """把数据库里存的视频文件路径转成网页可访问的 URL (挂载在 /media/videos/ 下)。"""
    if not video_path:
        return None
    try:
        rel = Path(video_path).resolve().relative_to(DEFAULT_VIDEO_DIR.resolve())
    except ValueError:
        return None
    return f"/media/videos/{rel.as_posix()}"


def _job_summary(job: JobInfo) -> dict:
    session = job.session
    recorder = session.recorder
    live_session_id = recorder.live_session.id if recorder else None
    broker = getattr(job, "event_broker", None)
    summary = broker.summary(live_session_id) if isinstance(broker, EventBroker) else None
    video_path = recorder.live_session.video_path if recorder else None
    room_title = recorder.live_session.room_title if recorder else None
    anchor_nickname = recorder.live_session.anchor_nickname if recorder else None
    broker_health = (
        broker.health()
        if isinstance(broker, EventBroker)
        else {
            "last_event_at": None,
            "dropped_events": 0,
            "subscriber_count": 0,
        }
    )
    client = session.client
    connection_state = getattr(client, "connection_state", None) if client else None
    last_connected_at = getattr(client, "last_connected_at", None) if client else None
    last_message_at = getattr(client, "last_message_at", None) if client else None
    reconnect_count = getattr(client, "reconnect_count", None) if client else None
    connection_error = getattr(client, "last_error", None) if client else None
    pending_writes = getattr(recorder, "pending_count", None) if recorder else None
    write_failures = getattr(recorder, "write_failures", None) if recorder else None
    last_flush_at = getattr(recorder, "last_flush_at", None) if recorder else None
    health = {
        **broker_health,
        "connection_state": connection_state if isinstance(connection_state, str) else "preparing",
        "last_connected_at": last_connected_at if isinstance(last_connected_at, (int, float)) else None,
        "last_message_at": last_message_at if isinstance(last_message_at, (int, float)) else None,
        "reconnect_count": reconnect_count if isinstance(reconnect_count, int) else 0,
        "connection_error": connection_error if isinstance(connection_error, str) else None,
        "pending_writes": pending_writes if isinstance(pending_writes, int) else 0,
        "write_failures": write_failures if isinstance(write_failures, int) else 0,
        "last_flush_at": last_flush_at if isinstance(last_flush_at, (int, float)) else None,
    }
    return {
        "job_id": job.job_id,
        "live_id": job.settings.live_id,
        "room_id": session.room_id,
        "session_id": live_session_id,
        "is_running": session.is_running(),
        "error": session.error,
        "record_video": job.settings.record_video,
        "poll_linkmic": job.settings.poll_linkmic,
        "has_login_cookie": bool(job.settings.login_cookie),
        "created_at": job.created_at,
        "summary": summary,
        "video_url": _video_url(video_path),
        "room_title": room_title,
        "anchor_nickname": anchor_nickname,
        "health": health,
    }


@app.post("/api/jobs")
def start_job(req: StartJobRequest):
    live_id = _extract_live_id(req.live_id)
    settings = Settings(
        live_id=live_id,
        db_url=DEFAULT_DB_URL,
        record_video=req.record_video,
        poll_linkmic=req.poll_linkmic,
        linkmic_poll_interval=req.linkmic_interval,
        login_cookie=resolve_cookie_input(req.cookie),
        ws_capture_dir=req.capture_ws if req.capture_ws and req.capture_ws != "off" else None,
        ws_capture_all=req.capture_all,
    )
    try:
        job = job_manager.start_job(settings)
    except DuplicateJobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RoomResolveError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 直接把启动失败原因透出给前端
        logger.exception("启动采集任务失败")
        raise HTTPException(status_code=400, detail=f"启动采集失败: {exc}") from exc
    return _job_summary(job)


@app.get("/api/jobs")
def list_jobs():
    return [_job_summary(job) for job in job_manager.list_jobs()]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    job = job_manager.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return _job_summary(job)


@app.post("/api/jobs/{job_id}/stop")
def stop_job(job_id: str):
    if not job_manager.stop_job(job_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


@app.websocket("/ws/jobs/{job_id}")
async def job_events_ws(websocket: WebSocket, job_id: str):
    job = job_manager.get_job(job_id)
    if job is None:
        await websocket.close(code=4404)
        return
    await websocket.accept()
    subscriber = job.event_broker.subscribe()
    try:
        while True:
            try:
                event = await asyncio.to_thread(subscriber.get, True, 1.0)
                await websocket.send_json(event)
            except queue.Empty:
                continue
    except WebSocketDisconnect:
        pass
    finally:
        job.event_broker.unsubscribe(subscriber)


@app.get("/api/rooms/{live_id}")
def get_room_status(live_id: str):
    live_id = _extract_live_id(live_id)
    resolver = DouyinRoomResolver(live_id)
    try:
        info = resolver.fetch_room_info(max_attempts=2, timeout=6)
    except RoomResolveError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("获取房间状态失败")
        raise HTTPException(status_code=400, detail=f"获取房间状态失败: {exc}") from exc
    status = info.get("status")
    return {
        "live_id": live_id,
        "room_id": resolver.room_id,
        "room_title": info.get("room_title") or info.get("title"),
        "status": status,
        "is_live": status == 2,
        "anchor_nickname": (info.get("anchor") or {}).get("nickname") or (info.get("owner") or {}).get("nickname"),
    }


@app.get("/api/rooms/{live_id}/stream")
def get_room_stream(live_id: str):
    live_id = _extract_live_id(live_id)
    resolver = DouyinRoomResolver(live_id)
    try:
        info = resolver.fetch_room_info(max_attempts=2, timeout=6)
    except RoomResolveError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("获取房间流地址失败")
        raise HTTPException(status_code=400, detail=f"获取房间流地址失败: {exc}") from exc
    try:
        flv_url = pick_flv_url(info)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    flv_map = (info.get("stream_url") or {}).get("flv_pull_url") or {}
    return {
        "live_id": live_id,
        "flv_url": flv_url,
        "flv_urls": flv_map,
    }


@app.api_route("/api/stream-proxy", methods=["GET", "HEAD"])
async def stream_proxy(url: str = Query(...), request: Request = None):
    from urllib.parse import urlparse

    import httpx

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="仅允许 http/https URL")

    forward_headers = {}
    for key in ("range", "accept", "user-agent", "referer", "if-range", "if-none-match"):
        if request and key in request.headers:
            forward_headers[key] = request.headers[key]

    client = httpx.AsyncClient()
    try:
        req = client.build_request(request.method if request else "GET", url, headers=forward_headers)
        response = await client.send(req, stream=True)

        resp_headers = dict(response.headers)
        resp_headers.pop("transfer-encoding", None)
        resp_headers.pop("connection", None)

        async def _iter():
            try:
                async for chunk in response.aiter_bytes():
                    yield chunk
            finally:
                await response.aclose()
                await client.aclose()

        return StreamingResponse(
            _iter(),
            status_code=response.status_code,
            headers=resp_headers,
            media_type=response.headers.get("content-type", "video/x-flv"),
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(status_code=502, detail=f"代理请求失败: {exc}")


@app.get("/api/sessions")
def list_sessions(
    live_id: str | None = None,
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    session_factory = make_session_factory(DEFAULT_DB_URL)
    with session_factory() as db:
        query = db.query(LiveSession)
        if live_id is not None:
            query = query.filter(LiveSession.live_id == _extract_live_id(live_id))
        rows = query.order_by(LiveSession.id.desc()).offset(offset).limit(limit).all()
        return [
            {
                "id": row.id,
                "live_id": row.live_id,
                "room_id": row.room_id,
                "room_title": row.room_title,
                "anchor_nickname": row.anchor_nickname,
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "ended_at": row.ended_at.isoformat() if row.ended_at else None,
                "video_url": _video_url(row.video_path),
            }
            for row in rows
        ]


@app.post("/api/sessions/{session_id}/close")
def close_session(session_id: int):
    session_factory = make_session_factory(DEFAULT_DB_URL)
    with session_factory() as db:
        row = db.get(LiveSession, session_id)
        if row is None:
            raise HTTPException(status_code=404, detail="会话不存在")
        if row.ended_at is not None:
            return {"ok": True, "already_closed": True}
        from datetime import datetime

        row.ended_at = datetime.now()
        db.commit()
    return {"ok": True}


def _analyzer(session_id: int) -> LiveAnalyzer:
    try:
        return LiveAnalyzer(DEFAULT_DB_URL, session_id=session_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/sessions/{session_id}/summary")
def session_summary(session_id: int):
    summary = _analyzer(session_id).summary()
    session_factory = make_session_factory(DEFAULT_DB_URL)
    with session_factory() as db:
        row = db.get(LiveSession, session_id)
        summary["video_url"] = _video_url(row.video_path) if row else None
    return summary


@app.get("/api/sessions/{session_id}/chat_trend")
def session_chat_trend(session_id: int, freq: str = "1min"):
    trend = _analyzer(session_id).chat_trend(freq)
    if trend.empty:
        return []
    trend = trend.reset_index().rename(columns={"received_at": "t"})
    return df_records(trend)


@app.get("/api/sessions/{session_id}/gift_leaderboard")
def session_gift_leaderboard(session_id: int, top_n: int = 20):
    return df_records(_analyzer(session_id).gift_leaderboard(top_n))


@app.get("/api/sessions/{session_id}/gift_types")
def session_gift_types(session_id: int):
    return df_records(_analyzer(session_id).gift_type_summary())


@app.get("/api/sessions/{session_id}/fans_club_members")
def session_fans_club_members(session_id: int, top_n: int = 20):
    return df_records(_analyzer(session_id).fans_club_members(top_n))


@app.get("/api/sessions/{session_id}/popularity")
def session_popularity(session_id: int):
    curve = _analyzer(session_id).popularity_curve()
    return df_records(curve.rename(columns={"received_at": "t"}))


@app.get("/api/sessions/{session_id}/top_words")
def session_top_words(session_id: int, top_n: int = 30):
    words = _analyzer(session_id).top_chat_words(top_n)
    return [{"word": w, "count": c} for w, c in words]


@app.get("/api/sessions/{session_id}/member_trend")
def session_member_trend(session_id: int, freq: str = "1min"):
    trend = _analyzer(session_id).member_trend(freq)
    if trend.empty:
        return []
    trend = trend.reset_index().rename(columns={"received_at": "t"})
    return df_records(trend)


@app.get("/api/sessions/{session_id}/social_trend")
def session_social_trend(session_id: int, freq: str = "1min"):
    trend = _analyzer(session_id).social_trend(freq)
    if trend.empty:
        return []
    trend = trend.reset_index().rename(columns={"received_at": "t"})
    return df_records(trend)


@app.get("/api/sessions/{session_id}/like_trend")
def session_like_trend(session_id: int, freq: str = "1min"):
    trend = _analyzer(session_id).like_trend(freq)
    if trend.empty:
        return []
    trend = trend.reset_index().rename(columns={"received_at": "t"})
    return df_records(trend)


@app.get("/api/sessions/{session_id}/pk_battles")
def session_pk_battles(session_id: int):
    return df_records(_analyzer(session_id).pk_battles())


@app.get("/api/sessions/{session_id}/linkmic")
def session_linkmic(session_id: int):
    return df_records(_analyzer(session_id).linkmic_events())


@app.get("/api/sessions/{session_id}/product_changes")
def session_product_changes(session_id: int):
    return df_records(_analyzer(session_id).product_changes())


@app.get("/api/sessions/{session_id}/live_shopping")
def session_live_shopping(session_id: int):
    return df_records(_analyzer(session_id).live_shopping_events())


@app.get("/api/sessions/{session_id}/room_ranks")
def session_room_ranks(session_id: int):
    return df_records(_analyzer(session_id).room_ranks())


@app.get("/api/sessions/{session_id}/room_messages")
def session_room_messages(session_id: int):
    return df_records(_analyzer(session_id).room_messages())


DEFAULT_VIDEO_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/media/videos", StaticFiles(directory=str(DEFAULT_VIDEO_DIR)), name="videos")

if FRONTEND_DIST.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
