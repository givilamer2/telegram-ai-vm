#!/usr/bin/env python3
"""Queue a Telegram "new bug found" notification through the T3 outbox.

Installed on the T3 VM as /usr/local/bin/assistant-notify-finding. Agents call
it when they verify a new bug bounty or pentest finding; it writes one atomic
JSON item to ~/.assistant/outbox, and the Telegram sentinel on the free VM
forwards it within a minute. Stdlib only, no network access, no secrets.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

OUTBOX_DIR = Path(
    os.environ.get(
        "ASSISTANT_OUTBOX_DIR", str(Path.home() / ".assistant" / "outbox")
    )
)
PROJECTS_DIR = Path.home() / ".t3" / "projects"

SEVERITIES = {
    "critical": "Critical",
    "high": "High",
    "medium": "Medium",
    "low": "Low",
    "info": "Info",
    "informational": "Info",
}
STATUSES = {
    "verified": "Verified",
    "confirmed": "Verified",
    "candidate": "Candidate",
    "unverified": "Candidate",
    "submitted": "Submitted",
    "reported": "Submitted",
    "triaged": "Triaged",
    "accepted": "Accepted",
    "duplicate": "Duplicate",
}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")


def clean_flat(value: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", value or "").strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def infer_repo(evidence: str) -> str:
    path = Path(evidence).expanduser()
    if path.is_absolute():
        try:
            relative = path.resolve().relative_to(PROJECTS_DIR.resolve())
            return relative.parts[0] if relative.parts else ""
        except (OSError, ValueError):
            pass
    try:
        relative = Path.cwd().resolve().relative_to(PROJECTS_DIR.resolve())
        return relative.parts[0] if relative.parts else ""
    except (OSError, ValueError):
        return ""


def normalize_evidence(evidence: str, repo: str) -> str:
    path = Path(evidence).expanduser()
    if repo and path.is_absolute():
        root = (PROJECTS_DIR / repo).resolve()
        try:
            path = path.resolve().relative_to(root)
        except (OSError, ValueError):
            pass
    return clean_flat(str(path), 240)


def format_text(
    *,
    target: str,
    severity: str,
    title: str,
    summary: str,
    status: str,
    evidence: str,
    link: str,
) -> str:
    lines = [
        f"**New bug found — {target}** · {severity}",
        f"**{title}**",
        summary,
        f"• Status: {status} · Evidence: {evidence}",
    ]
    if link:
        lines[-1] += f" · [Open]({link})"
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Queue a Telegram notification for a new verified bug finding."
    )
    parser.add_argument("--target", required=True, help="Program/target, e.g. 'Omarchy (HackerOne)'")
    parser.add_argument(
        "--severity",
        required=True,
        help="critical, high, medium, low, or info",
    )
    parser.add_argument(
        "--status",
        default="verified",
        help="verified (default), candidate, submitted, triaged, accepted",
    )
    parser.add_argument("--title", required=True, help="Short finding title")
    parser.add_argument(
        "--summary",
        required=True,
        help="1-2 sentence impact/description shown in Telegram",
    )
    parser.add_argument(
        "--evidence",
        required=True,
        help="Report path or finding directory, relative to the repo root",
    )
    parser.add_argument(
        "--repo",
        default="",
        help="bug-bounty or penetration-test (inferred from cwd/path when omitted)",
    )
    parser.add_argument("--link", default="", help="Optional https link to the report/submission")
    parser.add_argument("--id", default="", help="Optional stable id for deduplication")
    parser.add_argument("--force", action="store_true", help="Notify even if already queued/sent")
    parser.add_argument("--dry-run", action="store_true", help="Print the message without writing")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    severity_key = clean_flat(args.severity, 40).lower()
    if severity_key not in SEVERITIES:
        print(
            f"assistant-notify-finding: unknown severity {args.severity!r} "
            f"(use {', '.join(sorted(set(SEVERITIES)))})",
            file=sys.stderr,
        )
        return 2
    status_key = clean_flat(args.status, 40).lower()
    if status_key not in STATUSES:
        print(
            f"assistant-notify-finding: unknown status {args.status!r} "
            f"(use {', '.join(sorted(STATUSES))})",
            file=sys.stderr,
        )
        return 2

    target = clean_flat(args.target, 80)
    title = clean_flat(args.title, 200)
    summary = clean_flat(args.summary, 1200)
    link = clean_flat(args.link, 400)
    if not (target and title and summary):
        print("assistant-notify-finding: target, title and summary must not be empty", file=sys.stderr)
        return 2
    if link and not link.startswith(("https://", "http://")):
        print("assistant-notify-finding: --link must be an http(s) URL", file=sys.stderr)
        return 2

    repo = clean_flat(args.repo, 80)
    if not repo:
        repo = infer_repo(args.evidence)
    evidence = normalize_evidence(args.evidence, repo)
    if not evidence:
        print("assistant-notify-finding: evidence must not be empty", file=sys.stderr)
        return 2

    severity = SEVERITIES[severity_key]
    status = STATUSES[status_key]
    text = format_text(
        target=target,
        severity=severity,
        title=title,
        summary=summary,
        status=status,
        evidence=evidence,
        link=link,
    )

    explicit_id = clean_flat(args.id, 80)
    if explicit_id:
        if not ID_RE.match(explicit_id):
            print("assistant-notify-finding: --id may only contain [A-Za-z0-9._-]", file=sys.stderr)
            return 2
        slug = explicit_id
    else:
        dedupe_key = f"{repo}|{evidence}".lower()
        slug = hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:12]
    filename = f"finding-{slug}.json"

    payload = {
        "kind": "bug_found",
        "text": text,
        "priority": "urgent" if severity_key in {"critical", "high"} else "normal",
        "target": target,
        "severity": severity,
        "title": title,
        "summary": summary,
        "status": status,
        "evidence": evidence,
        "repo": repo,
        "link": link,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    if args.dry_run:
        print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))
        return 0

    OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    pending = OUTBOX_DIR / filename
    sent = OUTBOX_DIR / "sent" / filename
    if not args.force:
        for existing in (pending, sent):
            if existing.exists():
                print(f"already notified: {filename} ({existing.parent.name})")
                return 0

    fd, temporary = tempfile.mkstemp(prefix=f".{filename}.", dir=str(OUTBOX_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, pending)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    print(f"queued: {pending}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
