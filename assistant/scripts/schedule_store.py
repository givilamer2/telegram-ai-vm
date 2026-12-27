"""Persistent enable/disable flags for proactive scheduler jobs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from assistant_common import STATE_DIR, atomic_write_json, load_json, utc_now

SCHEDULE_FILE = "schedule.json"


def _state_path(state_dir: Path | str | None = None) -> Path:
    return Path(state_dir or STATE_DIR) / SCHEDULE_FILE


def _normalize_entry(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        enabled = value.get("enabled", True) is not False
        return {
            "enabled": enabled,
            "updated_at": value.get("updated_at"),
            "updated_by": str(value.get("updated_by") or ""),
        }
    if isinstance(value, bool):
        return {"enabled": value, "updated_at": None, "updated_by": ""}
    return {"enabled": True, "updated_at": None, "updated_by": ""}


def load_schedule(state_dir: Path | str | None = None) -> dict[str, Any]:
    raw = load_json(_state_path(state_dir), {})
    if not isinstance(raw, dict):
        raw = {}
    jobs_raw = raw.get("jobs") if isinstance(raw.get("jobs"), dict) else {}
    jobs: dict[str, dict[str, Any]] = {}
    for job_id, value in jobs_raw.items():
        key = str(job_id or "").strip()
        if key:
            jobs[key] = _normalize_entry(value)
    return {
        "updated_at": raw.get("updated_at"),
        "jobs": jobs,
    }


def job_enabled(job_id: str, state_dir: Path | str | None = None) -> bool:
    data = load_schedule(state_dir)
    entry = data["jobs"].get(str(job_id))
    if not entry:
        return True
    return bool(entry.get("enabled", True))


def set_job_enabled(
    job_id: str,
    enabled: bool,
    *,
    updated_by: str = "",
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    key = str(job_id or "").strip()
    if not key:
        raise ValueError("job_id is required")
    data = load_schedule(state_dir)
    now = utc_now().isoformat()
    data["jobs"][key] = {
        "enabled": bool(enabled),
        "updated_at": now,
        "updated_by": str(updated_by or ""),
    }
    data["updated_at"] = now
    atomic_write_json(_state_path(state_dir), data)
    return data
