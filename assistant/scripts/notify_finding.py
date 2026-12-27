#!/usr/bin/env python3
"""Queue a submitted-claim Telegram notification through the T3 outbox.

Installed on the T3 VM as /usr/local/bin/assistant-notify-finding. Owner
directive 2026-12-27: bug-bounty Telegram alerts are submitted-only; call it
only after a finding has actually been submitted (evidence under
<scope>/submitted/ with a submission URL). Non-submitted claimable/non-claimable
or in-review outcomes are skipped without writing to the outbox. It tracks
estimates in a cumulative ledger and writes one atomic JSON item to
~/.assistant/outbox, which the Telegram sentinel forwards within a minute.
Stdlib only, no network access, no secrets.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

OUTBOX_DIR = Path(
    os.environ.get(
        "ASSISTANT_OUTBOX_DIR", str(Path.home() / ".assistant" / "outbox")
    )
)
BOUNTIES_FILE = Path(
    os.environ.get(
        "ASSISTANT_BOUNTIES_FILE",
        str(OUTBOX_DIR.parent / "finding-bounties.json"),
    )
)
PROJECTS_DIR = Path(
    os.environ.get(
        "ASSISTANT_PROJECTS_DIR", str(Path.home() / ".t3" / "projects")
    )
)
REPO_URLS = {
    "bug-bounty": "https://github.com/givilamer2/bug-bounty/blob/main/",
}
LOCATION_RE = re.compile(
    r"^(hackerone|google-bbp)/(claimable|to_review|non-claimable|submitted)"
    r"/([^/]+)(?:/|$)"
)
BUG_FOLDER_RE = re.compile(r"^(\d{1,6})-(.+)$")
BUG_SCOPES = ("hackerone", "google-bbp")
BUG_STATES = ("claimable", "to_review", "non-claimable", "submitted")
SUBMISSION_URL_RE = re.compile(
    r"https?://(?:issuetracker\.google\.com/issues/\d+|hackerone\.com/reports/\d+)"
    r"(?:[/?#][^\s)\]>\"']*)?"
)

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
    if repo:
        root = (PROJECTS_DIR / repo).resolve()
        if path.is_absolute():
            try:
                path = path.resolve().relative_to(root)
            except (OSError, ValueError):
                pass
        else:
            candidate = root / path
            if candidate.is_dir():
                for name in ("report.md", "REPORT.md", "README.md"):
                    if (candidate / name).is_file():
                        path = path / name
                        break
            try:
                path = path.resolve().relative_to(root) if path.is_absolute() else path
            except (OSError, ValueError):
                pass
    return clean_flat(str(path), 240)


def parse_usd(raw: str) -> int | float:
    text = clean_flat(raw, 60).replace(",", "").replace("$", "")
    text = re.sub(r"(?i)\busd\b", "", text).strip()
    if not text:
        raise ValueError("empty bounty estimate")
    try:
        amount = Decimal(text)
    except InvalidOperation as error:
        raise ValueError(f"not a USD amount: {raw!r}") from error
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"bounty estimate must be a non-negative number: {raw!r}")
    amount = amount.quantize(Decimal("0.01"))
    if amount == amount.to_integral_value():
        return int(amount)
    return float(amount)


def to_decimal(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(0)


def format_usd(amount) -> str:
    value = to_decimal(amount)
    if value == value.to_integral_value():
        return f"${int(value):,}"
    return f"${value:,.2f}"


@contextmanager
def ledger_lock():
    BOUNTIES_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_path = BOUNTIES_FILE.with_name(BOUNTIES_FILE.name + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def load_ledger() -> dict:
    try:
        data = json.loads(BOUNTIES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "findings": {}}
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read bounty ledger {BOUNTIES_FILE}: {error}") from error
    if not isinstance(data, dict) or not isinstance(data.get("findings"), dict):
        raise ValueError(f"invalid bounty ledger format: {BOUNTIES_FILE}")
    return data


def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def parse_location(evidence: str) -> tuple[str, str, str] | None:
    match = LOCATION_RE.match(evidence)
    if not match:
        return None
    return match.group(1), match.group(2), match.group(3)


def parse_bug_id(folder: str) -> int | None:
    match = BUG_FOLDER_RE.match(folder)
    if not match:
        return None
    return int(match.group(1))


def bug_id_conflict(repo: str, evidence: str, bug_id: int) -> str:
    root = PROJECTS_DIR / repo
    if not root.is_dir():
        return ""
    current = (root / evidence).parent.resolve()
    conflicts = []
    for scope in BUG_SCOPES:
        for state in BUG_STATES:
            directory = root / scope / state
            if not directory.is_dir():
                continue
            try:
                entries = list(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_dir():
                    continue
                if parse_bug_id(entry.name) == bug_id and entry.resolve() != current:
                    conflicts.append(str(entry.relative_to(root)))
    return ", ".join(sorted(conflicts))


def finding_key(repo: str, evidence: str) -> str:
    location = parse_location(evidence)
    if location:
        scope, _state, folder = location
        bug_id = parse_bug_id(folder)
        if bug_id is not None:
            return f"{repo}|{scope}/bug-{bug_id}".lower()
    return f"{repo}|{evidence}".lower()


def report_link(repo: str, evidence: str, explicit: str) -> str:
    if explicit:
        return explicit
    base = REPO_URLS.get(repo.strip().lower())
    if not base:
        return ""
    return base + quote(evidence.lstrip("/"), safe="/")


def discover_submission_url(repo: str, evidence: str) -> str:
    finding_dir = (PROJECTS_DIR / repo / evidence).parent
    if not finding_dir.is_dir():
        return ""
    candidates = [finding_dir / "submission.md", finding_dir / "README.md"]
    candidates.extend(sorted(finding_dir.glob("*.json")))
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:200000]
        except OSError:
            continue
        match = SUBMISSION_URL_RE.search(text)
        if match:
            return match.group(0).rstrip(".,;)]")
    return ""


def report_is_pushed(repo: str, evidence: str) -> tuple[bool, str]:
    """Require auto-generated report links to exist on GitHub's main branch."""
    root = PROJECTS_DIR / repo
    if not (root / ".git").exists():
        return True, ""

    def in_origin_main() -> bool:
        return subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", f"origin/main:{evidence}"],
            check=False,
            capture_output=True,
        ).returncode == 0

    if in_origin_main():
        return True, ""
    if subprocess.run(
        ["git", "-C", str(root), "remote", "get-url", "origin"],
        check=False,
        capture_output=True,
    ).returncode == 0:
        try:
            subprocess.run(
                ["git", "-C", str(root), "fetch", "-q", "origin", "main"],
                check=False,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        if in_origin_main():
            return True, ""
    return (
        False,
        f"report not pushed to GitHub main yet: {repo}/{evidence}; "
        "commit and push it first, then rerun",
    )


SEVERITY_EMOJI = {
    "Critical": "🚨",
    "High": "🔴",
    "Medium": "🟠",
    "Low": "🟡",
    "Info": "🔵",
}


def format_text(
    *,
    bug_id: int,
    target: str,
    severity: str,
    title: str,
    status: str,
    link: str,
    submission_url: str,
    estimate,
    cumulative,
    claimable: bool,
    reason: str,
    state: str = "",
) -> str:
    emoji = SEVERITY_EMOJI.get(severity, "🔵")
    lines = [
        f"🐛 **Bug #{bug_id}** · {emoji} **{severity.upper()} — {target}**",
        "",
        f"**{title}**",
        "",
    ]
    footer = []
    if submission_url:
        footer.append(f"🔗 [Submission]({submission_url})")
        if link:
            footer.append(f"📄 [Report]({link})")
    elif link:
        footer.append(f"🔗 [Open report]({link})")
    if claimable:
        lines.extend(
            [
                f"💰 **Est. bounty:** `{format_usd(estimate)}`",
                f"📈 **Cumulative bounty:** `{format_usd(cumulative)}`",
                "",
            ]
        )
        footer.append(f"✅ {status}")
    else:
        if state == "to_review":
            label = "🔎 **In review:**"
            footer_label = "🔎 In review"
        else:
            label = "⚠️ **Non-claimable:**"
            footer_label = "❌ Non-claimable"
        lines.extend(
            [
                f"> {label} {reason}",
                "",
                f"📈 **Cumulative bounty:** `{format_usd(cumulative)}`",
                "",
            ]
        )
        footer.append(footer_label)
        if status not in ("Verified", "Candidate"):
            footer.append(f"📤 {status}")
    lines.append(" · ".join(footer))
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
    parser.add_argument(
        "--title",
        required=True,
        help="Short plain-language one-liner shown in Telegram",
    )
    parser.add_argument(
        "--summary",
        default="",
        help="Optional longer context stored in metadata (not shown in Telegram)",
    )
    parser.add_argument(
        "--evidence",
        required=True,
        help="Report file or finding directory, relative to the repo root",
    )
    parser.add_argument(
        "--repo",
        default="",
        help="Repository slug (inferred from cwd/path; only bug-bounty is accepted)",
    )
    parser.add_argument(
        "--claimable",
        required=True,
        type=str.lower,
        choices=["yes", "no"],
        help="Whether the Gemini Neon reviewer confirmed the bug is claimable",
    )
    parser.add_argument(
        "--reason",
        default="",
        help="Why the finding is non-claimable (required for --claimable no)",
    )
    parser.add_argument(
        "--bounty-estimate",
        required=True,
        help="Estimated bounty in USD (e.g. 1500); must be > 0 when claimable yes",
    )
    parser.add_argument(
        "--link",
        default="",
        help="Optional https link override (defaults to the GitHub report URL)",
    )
    parser.add_argument(
        "--submission-url",
        default="",
        help="Submission URL for submitted findings (auto-detected from submission.md/json if omitted)",
    )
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

    claimable = args.claimable == "yes"
    target = clean_flat(args.target, 60)
    title = clean_flat(args.title, 180)
    summary = clean_flat(args.summary, 1200)
    reason = clean_flat(args.reason, 400)
    explicit_link = clean_flat(args.link, 400)
    explicit_submission = clean_flat(args.submission_url, 400)
    if not (target and title):
        print("assistant-notify-finding: target and title must not be empty", file=sys.stderr)
        return 2
    if explicit_link and not explicit_link.startswith(("https://", "http://")):
        print("assistant-notify-finding: --link must be an http(s) URL", file=sys.stderr)
        return 2
    if explicit_submission and not explicit_submission.startswith(("https://", "http://")):
        print(
            "assistant-notify-finding: --submission-url must be an http(s) URL",
            file=sys.stderr,
        )
        return 2

    repo = clean_flat(args.repo, 80)
    if not repo:
        repo = infer_repo(args.evidence)
    if repo.strip().lower() != "bug-bounty":
        print(
            "assistant-notify-finding: Telegram bug alerts are only for the "
            "bug-bounty repository (pass --repo bug-bounty)",
            file=sys.stderr,
        )
        return 2
    repo = "bug-bounty"
    evidence = normalize_evidence(args.evidence, repo)
    if not evidence:
        print("assistant-notify-finding: evidence must not be empty", file=sys.stderr)
        return 2
    location = parse_location(evidence)
    if not location:
        print(
            "assistant-notify-finding: evidence must live under "
            "<scope>/{claimable,to_review,non-claimable,submitted}/; move the "
            "finding folder with git mv first",
            file=sys.stderr,
        )
        return 2
    _scope, state, folder = location
    if state != "submitted":
        print(
            "assistant-notify-finding: skipped (submitted-only policy): Telegram "
            "alerts are sent only for submitted findings; "
            f"{evidence} is under {state}/",
            file=sys.stderr,
        )
        return 0
    status_key = "submitted"
    bug_id = parse_bug_id(folder)
    if bug_id is None or bug_id <= 0:
        print(
            "assistant-notify-finding: finding folder must start with a positive "
            "unique integer bug ID (e.g. 0007-<target>-<bug>_bug); rename the "
            "folder with git mv first",
            file=sys.stderr,
        )
        return 2
    conflict = bug_id_conflict(repo, evidence, bug_id)
    if conflict:
        print(
            f"assistant-notify-finding: bug ID #{bug_id} is already used by "
            f"{conflict}; bug IDs must be unique across bug-bounty findings",
            file=sys.stderr,
        )
        return 2
    if not claimable and not reason:
        print(
            "assistant-notify-finding: --reason is required for --claimable no",
            file=sys.stderr,
        )
        return 2

    try:
        estimate = parse_usd(args.bounty_estimate)
    except ValueError as error:
        print(f"assistant-notify-finding: {error}", file=sys.stderr)
        return 2
    if claimable and estimate <= 0:
        print(
            "assistant-notify-finding: bounty estimate must be greater than $0 "
            "for a claimable finding",
            file=sys.stderr,
        )
        return 2

    severity = SEVERITIES[severity_key]
    status = STATUSES[status_key]
    link = report_link(repo, evidence, explicit_link)
    if not explicit_link and link:
        pushed, error = report_is_pushed(repo, evidence)
        if not pushed:
            print(f"assistant-notify-finding: {error}", file=sys.stderr)
            return 1
    submission_url = ""
    if state == "submitted":
        submission_url = explicit_submission or discover_submission_url(repo, evidence)
        if not submission_url:
            print(
                "assistant-notify-finding: submitted findings require a submission "
                "URL; pass --submission-url <url> or record the HackerOne report / "
                "Google IssueTracker URL in submission.md",
                file=sys.stderr,
            )
            return 2

    dedupe_key = finding_key(repo, evidence)
    explicit_id = clean_flat(args.id, 80)
    if explicit_id:
        if not ID_RE.match(explicit_id):
            print("assistant-notify-finding: --id may only contain [A-Za-z0-9._-]", file=sys.stderr)
            return 2
        slug = explicit_id
    else:
        slug = hashlib.sha256(dedupe_key.encode("utf-8")).hexdigest()[:12]
    filename = f"finding-{slug}.json"

    pending = OUTBOX_DIR / filename
    sent = OUTBOX_DIR / "sent" / filename
    try:
        with ledger_lock():
            ledger = load_ledger()
            findings = ledger.setdefault("findings", {})
            if not args.force:
                for existing in (pending, sent):
                    if existing.exists():
                        print(f"already notified: {filename} ({existing.parent.name})")
                        return 0

            now = datetime.now(timezone.utc).isoformat()
            current = {
                "bug_id": bug_id,
                "estimate": estimate,
                "target": target,
                "title": title,
                "severity": severity,
                "status": status,
                "evidence": evidence,
                "repo": repo,
                "updated_at": now,
            }
            updated_findings = dict(findings)
            if claimable:
                updated_findings[dedupe_key] = current
            else:
                updated_findings.pop(dedupe_key, None)
            cumulative = sum(
                (to_decimal(item.get("estimate")) for item in updated_findings.values()),
                Decimal(0),
            )
            text = format_text(
                bug_id=bug_id,
                target=target,
                severity=severity,
                title=title,
                status=status,
                link=link,
                submission_url=submission_url,
                estimate=estimate,
                cumulative=cumulative,
                claimable=claimable,
                reason=reason,
                state=state,
            )
            payload = {
                "kind": "bug_found",
                "bug_id": bug_id,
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
                "submission_url": submission_url,
                "claimable": claimable,
                "reason": reason,
                "bounty_estimate": estimate,
                "cumulative_bounty": (
                    int(cumulative)
                    if cumulative == cumulative.to_integral_value()
                    else float(cumulative)
                ),
                "created_at": now,
            }

            if args.dry_run:
                print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))
                return 0

            ledger["version"] = 1
            ledger["updated_at"] = now
            ledger["findings"] = updated_findings
            atomic_write_json(BOUNTIES_FILE, ledger)
            atomic_write_json(pending, payload)
    except ValueError as error:
        print(f"assistant-notify-finding: {error}", file=sys.stderr)
        return 1
    if claimable:
        mode = "claimable"
    elif state == "to_review":
        mode = "to-review"
    else:
        mode = "non-claimable"
    print(
        f"queued: {pending} (Bug #{bug_id}, {mode}, cumulative claimable {format_usd(cumulative)})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
