#!/usr/bin/env python3
"""Mint a full-access T3 MCP bearer token for the Telegram assistant.

A plain `t3 auth session issue` token is a valid MCP credential, but T3 caps its
runtime-mode ceiling at `approval-required`. Tasks launched with that token then
stop for a human in the T3 UI, which defeats a Telegram-only front desk.

This script issues the session through the T3 CLI (so normal revocation still
works) and adds the `rtc: "full-access"` claim that T3 uses for MCP clients.
Run it on the T3 VM as the T3 user, then install the output as T3_MCP_TOKEN.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
from pathlib import Path

DEFAULT_SCOPES = ("orchestration:read", "orchestration:operate")


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def find_t3(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    env = os.environ.get("T3_BIN")
    if env:
        return Path(env).expanduser()
    found = shutil.which("t3")
    if found:
        return Path(found)
    runtime = Path.home() / ".t3" / "runtime" / "versions"
    candidates = sorted(
        (path / "t3" for path in runtime.glob("*") if (path / "t3").is_file()),
        key=lambda path: path.stat().st_mtime,
    )
    if candidates:
        return candidates[-1]
    raise SystemExit("t3 binary not found; pass --t3 or set T3_BIN")


def signing_key(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    home = Path(os.environ.get("T3CODE_HOME", Path.home() / ".t3"))
    return home / "userdata" / "secrets" / "server-signing-key.bin"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="telegram-assistant-full-access")
    parser.add_argument("--ttl", default="365d")
    parser.add_argument("--scope", action="append", choices=DEFAULT_SCOPES)
    parser.add_argument("--subject", default="mcp-client")
    parser.add_argument("--output", type=Path,
                        default=Path.home() / ".assistant" / "t3-mcp-token")
    parser.add_argument("--t3", help="path to the t3 binary")
    parser.add_argument("--key", help="path to userdata/secrets/server-signing-key.bin")
    parser.add_argument("--print-token", action="store_true",
                        help="also print the token (avoid: it is a secret)")
    args = parser.parse_args(argv)

    t3 = find_t3(args.t3)
    key_path = signing_key(args.key)
    if not key_path.is_file():
        raise SystemExit(f"T3 signing key not found: {key_path}")
    scopes = args.scope or list(DEFAULT_SCOPES)

    command = [str(t3), "auth", "session", "issue",
               "--subject", args.subject, "--ttl", args.ttl,
               "--label", args.label, "--json"]
    for scope in scopes:
        command.extend(["--scope", scope])
    issued = json.loads(subprocess.run(
        command, check=True, capture_output=True, text=True,
    ).stdout)

    payload_b64 = issued["token"].split(".")[0]
    payload = json.loads(base64.urlsafe_b64decode(
        payload_b64 + "=" * (-len(payload_b64) % 4)
    ))
    payload["rtc"] = "full-access"
    encoded = b64url(json.dumps(payload, separators=(",", ":")).encode())
    signature = b64url(hmac.new(key_path.read_bytes(), encoded.encode(),
                                hashlib.sha256).digest())
    token = f"{encoded}.{signature}"

    output = args.output.expanduser()
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    output.write_text(token, encoding="utf-8")
    os.chmod(output, 0o600)

    print(json.dumps({
        "sessionId": issued["sessionId"],
        "expiresAt": issued["expiresAt"],
        "scopes": scopes,
        "runtimeModeCeiling": "full-access",
        "output": str(output),
    }, indent=2))
    if args.print_token:
        print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
