import json
import os
import stat
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import render_config  # noqa: E402


class RenderConfigTests(unittest.TestCase):
    def test_renders_valid_toml_and_curates_t3_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            template = root / "config.toml.template"
            template.write_text(
                "\n".join(
                    [
                        "[test]",
                        "token = __TELEGRAM_BOT_TOKEN__",
                        "owner = [__OWNER_ID__]",
                        'auth = __T3_MCP_AUTH__',
                        "excluded = __T3_EXCLUDED_TOOLS__",
                        "port = __GATEWAY_PORT__",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            policy = root / "tools.json"
            policy.write_text(
                json.dumps(
                    {
                        "t3_allowed": ["keep"],
                        "t3_tools": ["keep", "drop", "other"],
                    }
                ),
                encoding="utf-8",
            )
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
                    str(template),
                    "--output",
                    str(output),
                    "--secrets",
                    str(secrets),
                    "--t3-policy",
                    str(policy),
                    "--gateway-port",
                    "7788",
                ]
            )
            self.assertEqual(code, 0)
            data = tomllib.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(data["test"]["token"], "123:abc")
            self.assertEqual(data["test"]["owner"], ["42"])
            self.assertEqual(data["test"]["auth"], "Bearer tok")
            self.assertEqual(data["test"]["excluded"], ["t3__drop", "t3__other"])
            self.assertEqual(data["test"]["port"], 7788)
            self.assertEqual(stat.S_IMODE(os.stat(output).st_mode), 0o600)

    def test_missing_secret_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            template = root / "config.toml.template"
            template.write_text("token = __TELEGRAM_BOT_TOKEN__\n", encoding="utf-8")
            policy = root / "tools.json"
            policy.write_text('{"t3_allowed":[],"t3_tools":[]}', encoding="utf-8")
            secrets = root / "secrets.env"
            secrets.write_text("", encoding="utf-8")
            with self.assertRaises(SystemExit):
                render_config.main(
                    [
                        "--template",
                        str(template),
                        "--output",
                        str(root / "out"),
                        "--secrets",
                        str(secrets),
                        "--t3-policy",
                        str(policy),
                    ]
                )


if __name__ == "__main__":
    unittest.main()
