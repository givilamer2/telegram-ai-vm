import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import backup  # noqa: E402


class BackupTests(unittest.TestCase):
    def test_archive_contains_state_but_not_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config"
            workspace = config / "agents" / "assistant" / "workspace"
            (workspace / "state").mkdir(parents=True)
            (workspace / "state" / "calendar.json").write_text("{}", encoding="utf-8")
            (workspace / "memory").mkdir()
            with sqlite3.connect(workspace / "memory" / "brain.db") as db:
                db.execute("CREATE TABLE facts (id INTEGER)")
                db.execute("INSERT INTO facts VALUES (1)")
            (config / "data").mkdir()
            with sqlite3.connect(config / "data" / "sessions.db") as db:
                db.execute("CREATE TABLE sessions (id INTEGER)")
            (config / "config.toml").write_text("secret = 'nope'", encoding="utf-8")

            old_config = backup.CONFIG_DIR
            backup.CONFIG_DIR = config
            self.addCleanup(setattr, backup, "CONFIG_DIR", old_config)
            destination = root / "backups"
            archive = backup.run_once(destination=destination, bucket=None)
            with tarfile.open(archive) as handle:
                names = handle.getnames()
            self.assertTrue(any(name.endswith("state/calendar.json") for name in names))
            self.assertTrue(any(name.endswith("memory/brain.db") for name in names))
            self.assertTrue(any(name.endswith("data/sessions.db") for name in names))
            self.assertFalse(any("config.toml" in name for name in names))


if __name__ == "__main__":
    unittest.main()
