#!/usr/bin/env python3
"""Find and optionally terminate Chromium processes owned by this user.

A process is considered stray when it is orphaned (parent PID 1) or when its
command line points at a temporary profile under /tmp or /var/tmp. Managed
browsers with a profile under the user's home are reported separately and are
only touched with --all.

The script never signals another user's process, PID 1, itself, or its own
ancestors. --kill is always explicit; without it this is a dry run.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path

# Linux truncates /proc/<pid>/comm to 15 characters, so include both the full
# executable names and the observed truncated forms.
CHROMIUM_NAMES = {
    "chrome",
    "chromium",
    "chromium-browser",
    "chromium-browse",
    "google-chrome",
    "google-chrome-stable",
    "chrome-headless-shell",
    "chrome-headless",
    "chromium-headle",
    "headless_shell",
    "chrome_crashpad_handler",
    "chrome_crashpad",
}
TEMP_MARKERS = ("/tmp/", "/var/tmp/")
KILL_TIMEOUT_SECS = 3.0


def read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def parse_status(text: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in text.splitlines():
        key, separator, value = line.partition(":")
        if separator and key in {"Name", "Uid", "PPid", "VmRSS"}:
            fields[key] = value.strip()
    return fields


def executable_name(proc_dir: Path) -> str:
    try:
        return Path(os.readlink(proc_dir / "exe")).name
    except OSError:
        return ""


def process_info(pid: int, proc_root: Path) -> dict | None:
    proc_dir = proc_root / str(pid)
    status_text = read_text(proc_dir / "status")
    if not status_text:
        return None
    status = parse_status(status_text)
    try:
        uid = int(status["Uid"].split()[0])
        ppid = int(status["PPid"])
    except (KeyError, IndexError, ValueError):
        return None

    cmdline = read_text(proc_dir / "cmdline") or ""
    args = [part for part in cmdline.split("\0") if part]
    first = Path(args[0]).name if args else ""
    comm = status.get("Name", "")
    names = {comm, first, executable_name(proc_dir)}
    if not names & CHROMIUM_NAMES:
        return None

    try:
        rss_kb = int(status.get("VmRSS", "0 kB").split()[0])
    except (IndexError, ValueError):
        rss_kb = 0

    return {
        "pid": pid,
        "ppid": ppid,
        "uid": uid,
        "comm": comm or first,
        "rss_kb": rss_kb,
        "args": args,
    }


def scan(proc_root: Path, uid: int | None = None) -> list[dict]:
    wanted_uid = os.getuid() if uid is None else uid
    processes: list[dict] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return processes
    for entry in entries:
        if not entry.name.isdigit():
            continue
        info = process_info(int(entry.name), proc_root)
        if info is not None and info["uid"] == wanted_uid:
            processes.append(info)
    return sorted(processes, key=lambda item: item["pid"])


def is_stray(info: dict) -> bool:
    if info["ppid"] == 1:
        return True
    joined = " ".join(info["args"])
    return any(marker in joined for marker in TEMP_MARKERS)


def protected_pids(proc_root: Path) -> set[int]:
    protected = {1, os.getpid()}
    pid = os.getpid()
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        text = read_text(proc_root / str(pid) / "status")
        if not text:
            break
        try:
            pid = int(parse_status(text)["PPid"])
        except (KeyError, ValueError):
            break
        protected.add(pid)
    return protected


def terminate(pid: int) -> str:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "permission denied"

    deadline = time.monotonic() + KILL_TIMEOUT_SECS
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "terminated"
        except PermissionError:
            return "permission denied"
        time.sleep(0.1)

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return "terminated"
    except PermissionError:
        return "permission denied"
    return "killed"


def describe(info: dict) -> str:
    command = " ".join(info["args"])
    if len(command) > 240:
        command = command[:237] + "..."
    return (
        f"pid={info['pid']} ppid={info['ppid']} uid={info['uid']} "
        f"rss={info['rss_kb'] // 1024}MB stray={'yes' if is_stray(info) else 'no'} "
        f"{command}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kill", action="store_true", help="terminate selected processes")
    parser.add_argument("--all", action="store_true", help="include managed/home-profile browsers")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument(
        "--proc-root",
        type=Path,
        default=Path("/proc"),
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    processes = scan(args.proc_root)
    protected = protected_pids(Path("/proc"))
    owned = [item for item in processes if item["pid"] not in protected]
    stray = [item for item in owned if is_stray(item)]
    managed = [item for item in owned if not is_stray(item)]
    targets = owned if args.all else stray

    killed: list[dict] = []
    if args.kill:
        for info in targets:
            # Re-check immediately before signaling so a recycled PID cannot
            # make us kill an unrelated process.
            latest = process_info(info["pid"], args.proc_root)
            if latest is None or latest["uid"] != os.getuid():
                killed.append({"pid": info["pid"], "result": "gone"})
                continue
            killed.append({"pid": info["pid"], "result": terminate(info["pid"])})

    if args.json:
        print(
            json.dumps(
                {
                    "uid": os.getuid(),
                    "stray": stray,
                    "managed": managed,
                    "targets": [item["pid"] for item in targets],
                    "killed": killed,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0

    if not owned:
        print(f"no Chromium processes owned by uid {os.getuid()}")
        return 0
    print(f"Chromium processes owned by uid {os.getuid()}:")
    for info in owned:
        print(f"  {describe(info)}")
    if not args.kill:
        print("dry run: add --kill to terminate the stray processes (or --all --kill)")
        return 0
    if not targets:
        print("no stray Chromium processes to kill")
        return 0
    print("results:")
    for item in killed:
        print(f"  pid={item['pid']} {item['result']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
