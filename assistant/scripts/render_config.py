#!/usr/bin/env python3
"""Render config.toml.template into a ZeroClaw config without printing secrets."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

REQUIRED = ("TELEGRAM_BOT_TOKEN", "NTNU_API_KEY", "T3_MCP_TOKEN", "OWNER_ID")


def load_env(path: Path | None) -> dict[str, str]:
    values: dict[str, str] = {}
    if path is None or not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def toml_string(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise SystemExit("secret values must be single-line")
    return json.dumps(value, ensure_ascii=False)


def excluded_tools(policy_path: Path) -> str:
    policy = json.loads(policy_path.read_text(encoding="utf-8"))
    all_tools = policy.get("t3_tools", [])
    allowed = set(policy.get("t3_allowed", []))
    excluded = sorted("t3__" + name for name in all_tools if name not in allowed)
    if not excluded:
        return "[]"
    body = ",\n  ".join(toml_string(name) for name in excluded)
    return "[\n  " + body + ",\n]"


def render(template: str, values: dict[str, str]) -> str:
    result = template
    for key, value in values.items():
        result = result.replace(f"__{key}__", value)
    import re

    missing = sorted(set(re.findall(r"__[A-Z0-9_]+__", result)))
    if missing:
        raise SystemExit(f"unreplaced placeholders: {', '.join(missing)}")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--template", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--secrets", type=Path)
    parser.add_argument("--t3-policy", required=True, type=Path)
    parser.add_argument("--timezone", default="Europe/Oslo")
    parser.add_argument("--t3-host", default="t3code.europe-west1-c.c.robust-helix-466315-c6.internal")
    parser.add_argument("--t3-user", default="givilamer2")
    parser.add_argument("--gateway-port", default="7788")
    args = parser.parse_args(argv)

    env = load_env(args.secrets)
    env.update({key: value for key, value in os.environ.items() if key in REQUIRED})
    missing = [key for key in REQUIRED if not env.get(key)]
    if missing:
        raise SystemExit(
            "missing secrets: "
            + ", ".join(missing)
            + f". Add them to {args.secrets or 'the environment'}."
        )

    values = {
        "TELEGRAM_BOT_TOKEN": toml_string(env["TELEGRAM_BOT_TOKEN"]),
        "NTNU_API_KEY": toml_string(env["NTNU_API_KEY"]),
        "T3_MCP_TOKEN": toml_string(env["T3_MCP_TOKEN"]),
        "T3_MCP_AUTH": toml_string("Bearer " + env["T3_MCP_TOKEN"]),
        "OWNER_ID": toml_string(env["OWNER_ID"]),
        "T3_EXCLUDED_TOOLS": excluded_tools(args.t3_policy),
        "TIMEZONE": toml_string(args.timezone),
        "T3_HOST": toml_string(args.t3_host),
        "T3_USER": toml_string(args.t3_user),
        "GATEWAY_PORT": str(int(args.gateway_port)),
    }

    template = args.template.read_text(encoding="utf-8")
    rendered = render(template, values)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".config.", dir=str(args.output.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, args.output)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    print(f"wrote {args.output} ({len(rendered)} bytes, mode 0600)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
