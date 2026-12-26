"""Check the rendered shell policy for local housekeeping."""

from __future__ import annotations

import sys
import tempfile
import tomllib
import unittest
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import render_config  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# ZeroClaw 0.9.0 defaults. The template must keep all of them except /tmp,
# which it opens explicitly for cleanup.
ZEROCLAW_DEFAULT_FORBIDDEN = {
    "/etc",
    "/root",
    "/home",
    "/usr",
    "/bin",
    "/sbin",
    "/lib",
    "/opt",
    "/boot",
    "/dev",
    "/proc",
    "/sys",
    "/var",
    "/tmp",
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/.config",
}


def depth(prefix: str, path: str) -> int:
    """Number of path components in ``prefix`` when it contains ``path``."""
    prefix_path = PurePosixPath(prefix)
    path_path = PurePosixPath(path)
    if path_path == prefix_path or prefix_path in path_path.parents:
        return len(prefix_path.parts)
    return 0


def is_blocked(path: str, roots: list[str], forbidden: list[str]) -> bool:
    """Model ZeroClaw 0.9.0's deny-before-allow path rule."""
    allow_depth = max((depth(root, path) for root in roots), default=0)
    forbid_depth = max((depth(entry, path) for entry in forbidden), default=0)
    return forbid_depth > 0 and forbid_depth >= allow_depth


class HousekeepingPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temporary = tempfile.TemporaryDirectory()
        root = Path(cls.temporary.name)
        secrets = root / "secrets.env"
        secrets.write_text(
            "TELEGRAM_BOT_TOKEN='123:abc'\n"
            "NTNU_API_KEY=ntnu\n"
            "T3_MCP_TOKEN='tok'\n"
            "OWNER_ID='42'\n",
            encoding="utf-8",
        )
        output = root / "config.toml"
        code = render_config.main(
            [
                "--template",
                str(ROOT / "config" / "config.toml.template"),
                "--output",
                str(output),
                "--secrets",
                str(secrets),
                "--t3-policy",
                str(ROOT / "config" / "tools-policy.json"),
            ]
        )
        if code != 0:
            raise AssertionError("render_config failed")
        cls.data = tomllib.loads(output.read_text(encoding="utf-8"))
        cls.profile = cls.data["risk_profiles"]["assistant"]
        cls.roots = cls.profile["allowed_roots"]
        cls.forbidden = cls.profile["forbidden_paths"]

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temporary.cleanup()

    def test_allows_housekeeping_commands(self):
        commands = set(self.profile["allowed_commands"])
        self.assertTrue(
            {
                "df",
                "du",
                "free",
                "ps",
                "assistant-gcp-credits",
                "assistant-reap-chromium",
                "assistant-t3-housekeeping",
                "ls",
                "cat",
                "journalctl",
                "systemctl",
                "apt-get",
                "docker",
                "rm",
                "trash",
            }
            <= commands
        )
        self.assertFalse(self.profile["block_high_risk_commands"])

    def test_allows_read_and_cleanup_roots(self):
        self.assertTrue(
            {
                "/var/log",
                "/var/lib/telegram-assistant/agents",
                "/var/lib/telegram-assistant/data/state",
                "/var/cache/apt",
                "/tmp",
            }
            <= set(self.roots)
        )
        self.assertNotIn("/var/lib/telegram-assistant", self.roots)
        for dangerous in ("/", "/etc", "/opt", "/usr", "/root", "/home"):
            self.assertNotIn(dangerous, self.roots)

    def test_keeps_default_denylist_except_tmp(self):
        self.assertEqual(
            set(self.forbidden), (ZEROCLAW_DEFAULT_FORBIDDEN - {"/tmp"}) | {
                "/etc/telegram-assistant",
                "/var/lib/telegram-assistant/.ssh",
                "/var/lib/telegram-assistant/.secret_key",
                "/var/lib/telegram-assistant/config.toml",
                "/var/lib/telegram-assistant/data/gateway-admin.token",
                "/var/lib/telegram-assistant/data/state/runtime-trace.jsonl",
            }
        )

    def test_secret_and_system_paths_stay_blocked(self):
        blocked = [
            "/etc/telegram-assistant/secrets.env",
            "/var/lib/telegram-assistant",
            "/var/lib/telegram-assistant/.ssh/t3_query",
            "/var/lib/telegram-assistant/.secret_key",
            "/var/lib/telegram-assistant/config.toml",
            "/var/lib/telegram-assistant/config.toml.bak.1796084258",
            "/var/lib/telegram-assistant/data/gateway-admin.token",
            "/var/lib/telegram-assistant/data/state/runtime-trace.jsonl",
            "/var/lib/telegram-assistant/state/daemon_state.json",
            "/etc/passwd",
            "/opt/telegram-assistant/scripts/install.sh",
            "/usr/bin/apt-get",
            "/root/.ssh/id_rsa",
        ]
        for path in blocked:
            with self.subTest(path=path):
                self.assertTrue(is_blocked(path, self.roots, self.forbidden))

    def test_diagnostics_and_scoped_cleanup_are_allowed(self):
        allowed = [
            "/",
            "/var/log/syslog",
            "/var/log/journal/system.journal",
            "/var/lib/telegram-assistant/data/state",
            "/var/lib/telegram-assistant/data/state/costs.jsonl",
            "/var/lib/telegram-assistant/agents/assistant/workspace/file",
            "/var/cache/apt/archives/package.deb",
            "/tmp/assistant-scratch/file",
        ]
        for path in allowed:
            with self.subTest(path=path):
                self.assertFalse(is_blocked(path, self.roots, self.forbidden))

    def test_service_sandbox_stays_in_place(self):
        unit = (ROOT / "systemd" / "telegram-assistant.service").read_text(
            encoding="utf-8"
        )
        for line in (
            "SupplementaryGroups=systemd-journal adm",
            "NoNewPrivileges=yes",
            "PrivateTmp=yes",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "ReadWritePaths=/var/lib/telegram-assistant",
        ):
            self.assertIn(line, unit)
        for line in ("ReadWritePaths=/etc", "ReadWritePaths=/opt"):
            self.assertNotIn(line, unit)


if __name__ == "__main__":
    unittest.main()
