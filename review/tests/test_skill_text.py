"""Checks on the SKILL.md files Claude Code loads as skill text.

When Claude Code loads a skill it replaces `$ARGUMENTS`, `$ARGUMENTS[N]` and
`$N` with the invocation's arguments, counting from `$0`. A shell `$1` in a
skill's bash block is therefore rewritten before the model sees it. Run with:

    python3 -m unittest discover review/tests
"""
import re
import unittest
from pathlib import Path

_SKILLS = Path(__file__).resolve().parents[1] / "skills"
_SUBSTITUTED = re.compile(r"\$[0-9]|\$ARGUMENTS")


class SkillTextTest(unittest.TestCase):
    def test_skills_exist(self):
        self.assertTrue(list(_SKILLS.glob("*/SKILL.md")))

    def test_no_argument_placeholders(self):
        hits = []
        for skill in sorted(_SKILLS.glob("*/SKILL.md")):
            for n, line in enumerate(skill.read_text().splitlines(), 1):
                if _SUBSTITUTED.search(line):
                    hits.append(f"{skill.relative_to(_SKILLS)}:{n}: {line.strip()}")
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
