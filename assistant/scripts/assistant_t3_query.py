#!/usr/bin/env python3
"""Forced-command helper for the Telegram assistant's T3 queries.

Installed on the T3 VM as /usr/local/bin/assistant-t3-query and restricted in
authorized_keys with:

    command="/usr/local/bin/assistant-t3-query",no-pty,no-port-forwarding,...

It accepts only: threads, thread <uuid>, outbox, outbox-ack <file>,
reap-chromium [--kill] [--all] [--json], ping.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

UUID_RE = re.compile(r"^(?:mcp:)?[0-9a-fA-F-]{36}$")
OUTBOX_RE = re.compile(r"^[A-Za-z0-9._-]+\.json$")
RECENT_HOURS = int(os.environ.get("T3_RECENT_HOURS", "72"))
PROJECTS_FILE = Path(
    os.environ.get("T3_PROJECTS_FILE", "/etc/telegram-assistant/t3-projects.json")
)
OUTBOX_DIR = Path(os.environ.get("T3_OUTBOX_DIR", str(Path.home() / ".assistant/outbox")))
T3_BIN = os.environ.get("T3_BIN") or shutil.which("t3") or str(
    Path.home() / ".local/bin/t3"
)
T3_CONTAINER = os.environ.get("T3_CONTAINER", "devbox")
T3_CONTAINER_USER = os.environ.get("T3_CONTAINER_USER", "dev")
T3_CONTAINER_HOME = os.environ.get("T3_CONTAINER_HOME", "/home/dev")
_CONTAINER_T3_BINS: dict[str, str | None] = {}
REAPER_BIN = os.environ.get(
    "T3_REAPER_BIN", "/usr/local/bin/assistant-reap-chromium"
)
REAPER_FLAGS = {"--kill", "--all", "--json"}


def emit(payload) -> None:
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)


def fail(message: str, code: int = 1) -> None:
    emit({"error": message})
    raise SystemExit(code)


def load_projects() -> list[str]:
    try:
        data = json.loads(PROJECTS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except (OSError, json.JSONDecodeError) as error:
        fail(f"cannot read {PROJECTS_FILE}: {error}")
    projects = data.get("projects", []) if isinstance(data, dict) else data
    if not isinstance(projects, list):
        fail("projects file must contain a list or {projects: [...]}")
    cleaned = [str(item) for item in projects if str(item).strip()]
    if not cleaned:
        default = Path.home() / "telegram-ai-vm"
        if default.is_dir():
            cleaned = [str(default)]
    return [path for path in cleaned if Path(path).is_dir()]


def _container_t3_bin(docker: str, container: str) -> str | None:
    if container in _CONTAINER_T3_BINS:
        return _CONTAINER_T3_BINS[container]
    binary = os.environ.get("T3_CONTAINER_BIN", "").strip()
    if not binary:
        command = (
            f"ls -1t {shlex.quote(T3_CONTAINER_HOME)}/.t3/runtime/versions/*/t3 "
            "2>/dev/null | head -1"
        )
        try:
            result = subprocess.run(
                [
                    docker,
                    "exec",
                    "-u",
                    T3_CONTAINER_USER,
                    "-e",
                    f"HOME={T3_CONTAINER_HOME}",
                    container,
                    "sh",
                    "-lc",
                    command,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is not None and result.returncode == 0:
            binary = result.stdout.strip()
    _CONTAINER_T3_BINS[container] = binary or None
    return _CONTAINER_T3_BINS[container]


def t3_command(args: list[str], cwd: Path) -> list[str]:
    if Path(T3_BIN).is_file():
        return [T3_BIN, *args]
    docker = shutil.which("docker")
    if docker:
        binary = _container_t3_bin(docker, T3_CONTAINER)
        if binary:
            return [
                docker,
                "exec",
                "-u",
                T3_CONTAINER_USER,
                "-e",
                f"HOME={T3_CONTAINER_HOME}",
                "-w",
                str(cwd),
                T3_CONTAINER,
                binary,
                *args,
            ]
    return [T3_BIN, *args]


def run_t3(args: list[str], cwd: Path) -> dict | list | None:
    command = t3_command(args, cwd)
    try:
        result = subprocess.run(
            command,
            cwd=str(cwd),
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"t3 {' '.join(args)} failed in {cwd}: {error}", file=sys.stderr)
        return None
    if result.returncode != 0:
        print(
            f"t3 {' '.join(args)} failed in {cwd}: {result.stderr.strip()[:300]}",
            file=sys.stderr,
        )
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        print(f"t3 returned invalid JSON in {cwd}: {error}", file=sys.stderr)
        return None


def _state_db_candidates(projects: list[str]) -> list[Path]:
    candidates: list[Path] = []
    configured = os.environ.get("T3_STATE_DB", "").strip()
    if configured:
        candidates.append(Path(configured))
    for project in projects:
        path = Path(project)
        for parent in (path, *path.parents):
            candidates.append(parent / "userdata" / "statev2.sqlite")
    candidates.extend(
        [
            Path("/srv/devbox/t3/userdata/statev2.sqlite"),
            Path.home() / ".t3" / "userdata" / "statev2.sqlite",
        ]
    )
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        try:
            if candidate.is_file():
                unique.append(candidate)
        except OSError:
            continue
    return unique


def _open_state_db(projects: list[str]) -> sqlite3.Connection | None:
    for path in _state_db_candidates(projects):
        try:
            connection = sqlite3.connect(
                f"file:{path}?mode=ro", uri=True, timeout=5
            )
            connection.execute("SELECT 1").fetchone()
            return connection
        except sqlite3.Error:
            continue
    return None


def _first_user_text(connection: sqlite3.Connection, thread_id: str) -> str:
    try:
        rows = connection.execute(
            "SELECT payload_json FROM orchestration_v2_projection_messages "
            "WHERE thread_id = ? AND role = 'user' ORDER BY created_at LIMIT 20",
            (thread_id,),
        ).fetchall()
    except sqlite3.Error:
        rows = []
    fallback = ""
    for (payload_json,) in rows:
        try:
            payload = json.loads(payload_json or "{}")
        except (TypeError, json.JSONDecodeError):
            continue
        text = str(payload.get("text") or "").strip()
        if not text:
            continue
        if not fallback:
            fallback = text
        if str(payload.get("createdBy") or "") == "user":
            return text
    if fallback:
        return fallback
    try:
        row = connection.execute(
            "SELECT text FROM projection_thread_messages "
            "WHERE thread_id = ? AND role = 'user' ORDER BY created_at LIMIT 1",
            (thread_id,),
        ).fetchone()
    except sqlite3.Error:
        row = None
    if row and row[0]:
        return str(row[0]).strip()
    return ""


def enrich_titles(items: list, projects: list[str]) -> list:
    truncated = [
        item
        for item in items
        if isinstance(item, dict)
        and str(item.get("threadId") or "")
        and str(item.get("title") or "").endswith(("...", "…"))
    ]
    if not truncated:
        return items
    connection = _open_state_db(projects)
    if connection is None:
        return items
    try:
        for item in truncated:
            text = _first_user_text(connection, str(item["threadId"]))
            if not text:
                continue
            title = re.sub(r"\s+", " ", text).strip()
            if title:
                item["title"] = title
    finally:
        connection.close()
    return items


def recent(thread: dict) -> bool:
    stamp = thread.get("updatedAt") or thread.get("createdAt")
    if not stamp:
        return True
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed >= datetime.now(timezone.utc) - timedelta(hours=RECENT_HOURS)


def threads() -> None:
    projects = load_projects()
    merged: dict[str, dict] = {}
    for project in projects:
        data = run_t3(["thread", "list", "--json"], Path(project))
        if not isinstance(data, list):
            continue
        for thread in data:
            if not isinstance(thread, dict):
                continue
            thread_id = thread.get("threadId")
            status = thread.get("status")
            if not thread_id or status in {"idle", "cancelled"}:
                continue
            if not recent(thread):
                continue
            merged[thread_id] = thread
    ordered = sorted(
        merged.values(),
        key=lambda item: item.get("updatedAt", ""),
        reverse=True,
    )
    enrich_titles(ordered, projects)
    emit(ordered)


def thread_detail(thread_id: str) -> None:
    if not UUID_RE.match(thread_id):
        fail("invalid thread id", 2)
    projects = load_projects()
    for project in projects:
        data = run_t3(
            ["thread", "show", "--json", "--messages", "3", thread_id],
            Path(project),
        )
        if isinstance(data, dict) and data.get("thread"):
            enrich_titles([data["thread"]], projects)
            emit(data)
            return
    fail("thread not found", 3)


def outbox() -> None:
    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for path in sorted(OUTBOX_DIR.glob("*.json")):
        if not OUTBOX_RE.match(path.name):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            print(f"skipping {path.name}: {error}", file=sys.stderr)
            continue
        items.append({"name": path.name, "payload": payload})
    emit(items)


def outbox_ack(name: str) -> None:
    if not OUTBOX_RE.match(name):
        fail("invalid outbox name", 2)
    source = OUTBOX_DIR / name
    if not source.exists():
        fail("outbox file not found", 3)
    sent = OUTBOX_DIR / "sent"
    sent.mkdir(parents=True, exist_ok=True)
    source.replace(sent / name)
    emit({"ok": True, "name": name})


def reap_chromium(args: list[str]) -> int:
    if any(argument not in REAPER_FLAGS for argument in args):
        fail("denied", 2)
    try:
        result = subprocess.run(
            [REAPER_BIN, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        fail(f"chromium reaper failed: {error}")
    if result.stdout:
        print(result.stdout, end="")
    if result.stderr:
        print(result.stderr, end="", file=sys.stderr)
    return result.returncode


def main() -> int:
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "").strip()
    try:
        parts = shlex.split(command)
    except ValueError:
        fail("invalid command", 2)
    if parts == ["ping"]:
        emit({"ok": True, "t3": T3_BIN, "projects": load_projects()})
        return 0
    if parts == ["threads"]:
        threads()
        return 0
    if len(parts) == 2 and parts[0] == "thread":
        thread_detail(parts[1])
        return 0
    if parts == ["outbox"]:
        outbox()
        return 0
    if len(parts) == 2 and parts[0] == "outbox-ack":
        outbox_ack(parts[1])
        return 0
    if parts and parts[0] == "reap-chromium":
        return reap_chromium(parts[1:])
    fail("denied", 2)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
