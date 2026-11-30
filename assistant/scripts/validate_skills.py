#!/usr/bin/env python3
"""Validate shared SKILL.md files before they are mounted into any agent."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SECRET_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|BEGIN [A-Z ]*PRIVATE KEY)")


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError("missing opening ---")
    values: dict[str, str] = {}
    end = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"invalid frontmatter line {index + 1}: {line!r}")
        key, value = line.split(":", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        values[key.strip()] = value
    if end is None:
        raise ValueError("missing closing ---")
    return values, "\n".join(lines[end + 1 :])


def validate(root: Path) -> tuple[list[str], list[dict]]:
    errors: list[str] = []
    records: list[dict] = []
    names: dict[str, Path] = {}
    if not root.is_dir():
        return [f"skills directory not found: {root}"], records
    for directory in sorted(path for path in root.iterdir() if path.is_dir()):
        skill_file = directory / "SKILL.md"
        if not skill_file.exists():
            errors.append(f"{directory.name}: missing SKILL.md")
            continue
        try:
            front, body = parse_frontmatter(skill_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            errors.append(f"{directory.name}: {error}")
            continue
        name = front.get("name", "")
        description = front.get("description", "")
        surfaces = [item.strip() for item in front.get("surfaces", "").split(",") if item.strip()]
        if not name:
            errors.append(f"{directory.name}: missing name")
        elif not NAME_RE.match(name):
            errors.append(f"{directory.name}: invalid name {name!r}")
        elif name != directory.name:
            errors.append(f"{directory.name}: name {name!r} does not match directory")
        if name in names:
            errors.append(f"{directory.name}: duplicate skill name {name!r} (also {names[name]})")
        else:
            names[name] = directory
        if not surfaces:
            errors.append(f"{directory.name}: missing surfaces (zeroclaw, t3, or both)")
        invalid_surfaces = sorted(set(surfaces) - {"zeroclaw", "t3"})
        if invalid_surfaces:
            errors.append(f"{directory.name}: invalid surfaces {invalid_surfaces}")
        if not description:
            errors.append(f"{directory.name}: missing description")
        elif len(description) > 1024:
            errors.append(f"{directory.name}: description is longer than 1024 chars")
        if len(name.encode()) > 64:
            errors.append(f"{directory.name}: name is longer than 64 bytes")
        combined = skill_file.read_text(encoding="utf-8")
        if SECRET_RE.search(combined):
            errors.append(f"{directory.name}: looks like it contains a secret")
        if "TODO" in description:
            errors.append(f"{directory.name}: description still contains TODO")
        records.append(
            {
                "name": name,
                "directory": str(directory),
                "description": description,
                "always": front.get("always", "false").lower() == "true",
                "surfaces": surfaces,
            }
        )
    return errors, records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "skills",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    errors, records = validate(args.root)
    if args.json:
        print(json.dumps({"errors": errors, "skills": records}, indent=2))
    else:
        for record in records:
            marker = "always" if record["always"] else "on-demand"
            print(f"ok  {record['name']:<24} {marker:<9} {record['description'][:70]}")
        for error in errors:
            print(f"err {error}", file=sys.stderr)
        print(f"{len(records)} skill(s), {len(errors)} error(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
