import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import validate_skills  # noqa: E402


class ValidateSkillsTests(unittest.TestCase):
    def test_valid_skill(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "good-skill"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nname: good-skill\nsurfaces: zeroclaw, t3\ndescription: Use when testing the validator.\n---\n\n# Good\n",
                encoding="utf-8",
            )
            errors, records = validate_skills.validate(root)
        self.assertEqual(errors, [])
        self.assertEqual(records[0]["name"], "good-skill")

    def test_missing_description_and_bad_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "Bad_Name"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nname: Bad_Name\nsurfaces: zeroclaw\n---\n\n# Bad\n", encoding="utf-8"
            )
            errors, _ = validate_skills.validate(root)
        self.assertTrue(any("invalid name" in error for error in errors))
        self.assertTrue(any("missing description" in error for error in errors))

    def test_missing_or_invalid_surfaces(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "surface-less"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nname: surface-less\nsurfaces: nowhere\ndescription: Use when testing surfaces.\n---\n",
                encoding="utf-8",
            )
            errors, _ = validate_skills.validate(root)
        self.assertTrue(any("invalid surfaces" in error for error in errors))

    def test_secret_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            skill = root / "leak"
            skill.mkdir()
            (skill / "SKILL.md").write_text(
                "---\nname: leak\nsurfaces: zeroclaw\ndescription: Use when testing a leak.\n---\n\n"
                "token=sk-abcdefghijklmnopqrstuvwx\n",
                encoding="utf-8",
            )
            errors, _ = validate_skills.validate(root)
        self.assertTrue(any("secret" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
