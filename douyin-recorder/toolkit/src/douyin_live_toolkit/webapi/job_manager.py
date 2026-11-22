"""管理多个并发采集任务，并向多个前端订阅者广播实时事件。"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field

from ..config import Settings
from ..pipeline import LiveCollectionSession


class DuplicateJobError(RuntimeError):
    """同一个直播入口已经存在启动中或运行中的采集任务。"""


class EventBroker:
    """线程安全的多订阅者广播器，保留少量最近事件供页面重连。"""

    def __init__(self, *, history_size: int = 500, subscriber_queue_size: int = 1000):
        self._history: deque[dict] = deque(maxlen=history_size)
        self._subscribers: set[queue.Queue[dict]] = set()
        self._subscriber_queue_size = subscriber_queue_size
        self._counts: Counter[str] = Counter()
        self._gift_total_value = 0
        self._like_total = 0
        self._last_event_at: float | None = None
        self._dropped_events = 0
        self._sequence = 0
        self._lock = threading.Lock()

    def publish(self, kind: str, data: dict) -> None:
        with self._lock:
            self._sequence += 1
            event = {"kind": kind, "data": data, "ts": time.time(), "seq": self._sequence}
            self._history.append(event)
            self._counts[kind] += 1
            self._last_event_at = event["ts"]
            if kind == "gift":
                self._gift_total_value += int(data.get("combo_count") or 0) * int(data.get("diamond_count") or 0)
            elif kind == "like":
                self._like_total += int(data.get("count") or 0)

            for subscriber in tuple(self._subscribers):
                try:
                    subscriber.put_nowait(event)
                except queue.Full:
                    try:
                        subscriber.get_nowait()
                        subscriber.put_nowait(event)
                    except (queue.Empty, queue.Full):
                        pass
                    self._dropped_events += 1

    def subscribe(self, *, replay_limit: int = 100) -> queue.Queue[dict]:
        subscriber: queue.Queue[dict] = queue.Queue(maxsize=self._subscriber_queue_size)
        with self._lock:
            if replay_limit > 0:
                for event in list(self._history)[-replay_limit:]:
                    subscriber.put_nowait(event)
            self._subscribers.add(subscriber)
        return subscriber

    def unsubscribe(self, subscriber: queue.Queue[dict]) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def summary(self, session_id: int | None) -> dict | None:
        if session_id is None:
            return None
        with self._lock:
            member_count = self._counts["member"]
            follow_count = self._counts["social"]
            return {
                "session_id": session_id,
                "chat_count": self._counts["chat"],
                "gift_count": self._counts["gift"],
                "gift_total_value": self._gift_total_value,
                "member_count": member_count,
                "like_total": self._like_total,
                "follow_count": follow_count,
                "conversion_rate": follow_count / member_count if member_count else 0.0,
            }

    def health(self) -> dict:
        with self._lock:
            return {
                "last_event_at": self._last_event_at,
                "dropped_events": self._dropped_events,
                "subscriber_count": len(self._subscribers),
            }


@dataclass
class JobInfo:
    job_id: str
    settings: Settings
    session: LiveCollectionSession
    event_broker: EventBroker
    created_at: float = field(default_factory=time.time)


class JobManager:
    def __init__(self):
        self._jobs: dict[str, JobInfo] = {}
        self._starting_live_ids: set[str] = set()
        self._lock = threading.Lock()

    def start_job(self, settings: Settings) -> JobInfo:
        """同步解析房间并启动采集线程；同一 live_id 只允许一个活动任务。"""
        with self._lock:
            duplicate = settings.live_id in self._starting_live_ids or any(
                job.settings.live_id == settings.live_id and job.session.is_running() for job in self._jobs.values()
            )
            if duplicate:
                raise DuplicateJobError(f"直播间 {settings.live_id} 已在采集中")
            self._starting_live_ids.add(settings.live_id)

        broker = EventBroker()
        session = LiveCollectionSession(settings, on_event=broker.publish)
        try:
            session.prepare()
            job_id = uuid.uuid4().hex[:8]
            job = JobInfo(job_id=job_id, settings=settings, session=session, event_broker=broker)
            with self._lock:
                self._jobs[job_id] = job
            try:
                session.start_in_thread()
            except Exception:
                with self._lock:
                    self._jobs.pop(job_id, None)
                session._cleanup()
                raise
            return job
        except Exception:
            if session.finished_at is None and not session.is_running():
                session._cleanup()
            raise
        finally:
            with self._lock:
                self._starting_live_ids.discard(settings.live_id)

    def stop_job(self, job_id: str) -> bool:
        job = self.get_job(job_id)
        if job is None:
            return False
        job.session.stop()
        return True

    def get_job(self, job_id: str) -> JobInfo | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[JobInfo]:
        self.prune_finished()
        with self._lock:
            return list(self._jobs.values())

    def prune_finished(self, *, max_age: float = 300.0) -> int:
        now = time.time()
        with self._lock:
            expired = [
                job_id
                for job_id, job in self._jobs.items()
                if isinstance(job.session.finished_at, (int, float)) and now - job.session.finished_at >= max_age
            ]
            for job_id in expired:
                self._jobs.pop(job_id, None)
            return len(expired)

    def stop_all(self, *, timeout_per_job: float = 10.0) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.session.stop()
        for job in jobs:
            job.session.wait(timeout=timeout_per_job)


job_manager = JobManager()
