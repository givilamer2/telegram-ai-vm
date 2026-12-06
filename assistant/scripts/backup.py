#!/usr/bin/env python3
"""Back up assistant state without copying rendered secrets or config."""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from assistant_common import CONFIG_DIR, log  # noqa: E402

DEFAULT_DESTINATION = Path(
    os.environ.get("ASSISTANT_BACKUP_DIR", "/var/backups/telegram-assistant")
)


def backup_sqlite(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def stage_tree(source: Path, stage: Path) -> None:
    if not source.exists():
        return
    for root, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = [name for name in dirs if name not in {"__pycache__", ".venv"}]
        root_path = Path(root)
        relative = root_path.relative_to(source)
        target_root = stage / relative
        target_root.mkdir(parents=True, exist_ok=True)
        for name in files:
            source_file = root_path / name
            if name.endswith(("-wal", "-shm")):
                continue
            try:
                if not stat.S_ISREG(source_file.lstat().st_mode):
                    continue
            except OSError:
                continue
            target_file = target_root / name
            if name.endswith(".db"):
                try:
                    backup_sqlite(source_file, target_file)
                except sqlite3.Error as error:
                    log(f"sqlite backup failed for {source_file}: {error}")
            else:
                shutil.copy2(source_file, target_file)


def run_once(
    *,
    destination: Path = DEFAULT_DESTINATION,
    keep_days: int = 14,
    bucket: str | None = None,
    now: datetime | None = None,
) -> Path:
    current = now or datetime.now(timezone.utc)
    destination.mkdir(parents=True, exist_ok=True)
    archive = destination / f"assistant-{current:%Y%m%dT%H%M%SZ}.tar.gz"
    with tempfile.TemporaryDirectory(prefix="assistant-backup-") as temporary:
        stage = Path(temporary) / "assistant"
        stage.mkdir()
        stage_tree(CONFIG_DIR / "agents/assistant/workspace", stage / "workspace")
        stage_tree(CONFIG_DIR / "data", stage / "data")
        with tarfile.open(archive, "w:gz") as handle:
            handle.add(stage, arcname="assistant")
    if bucket:
        try:
            subprocess.run(
                ["gcloud", "storage", "cp", str(archive), bucket.rstrip("/") + "/"],
                check=False,
                timeout=300,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            log(f"cloud backup failed: {error}")
    cutoff = current.timestamp() - keep_days * 86400
    for old in destination.glob("assistant-*.tar.gz"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError:
            pass
    return archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--keep-days", type=int, default=14)
    parser.add_argument("--bucket", default=os.environ.get("ASSISTANT_BACKUP_BUCKET", ""))
    args = parser.parse_args(argv)
    archive = run_once(
        destination=args.destination,
        keep_days=max(1, args.keep_days),
        bucket=args.bucket or None,
    )
    print(archive)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
