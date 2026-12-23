"""Structural tests for the trivia-backed session skills.

These pin the trivia calls and ordering rules write-handoff, read-handoff,
recall-focus and start-session depend on, and keep any other memory store out
of them. Run with:

    python3 session-mgmt/tests/test_memory_skills.py

`unittest discover` does not work on this directory: it has no __init__.py, and
Python refuses a start directory that is not importable.
"""
import hashlib
import re
import unittest
from pathlib import Path

_SKILLS_DIR = Path(__file__).resolve().parents[1] / "skills"

SKILLS = ("write-handoff", "read-handoff", "recall-focus")
ALL_SKILLS = SKILLS + ("start-session", "exit-session")

# SHA-256 of private names the skills must not mention, so the list does not
# publish them.
_PRIVATE_NAME_DIGESTS = frozenset({
    "6d42955ab8b67db024c856becc5b27ccc1dc998a858ae040d7ed0e7db462fc2a",
    "96a4322e9765b575b65d996776877853bd62192aae28c443220e42af024c6531",
    "b4daa258350543c622efd02f1f77b09b614a739fd38a27e236971fbd9c20afa1",
})


def _skill(name: str) -> tuple[dict, str]:
    """Return (frontmatter, body) of a skill's SKILL.md.

    Reads only the frontmatter shapes the skills use: `key: value` lines and
    `key: >-` folded blocks.
    """
    text = (_SKILLS_DIR / name / "SKILL.md").read_text()
    match = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not match:
        raise AssertionError(f"{name}: SKILL.md has no frontmatter")
    head, body = match.groups()
    fm: dict = {}
    key = None
    for line in head.splitlines():
        top = re.match(r"([A-Za-z][\w-]*):\s*(.*)", line)
        if top and not line.startswith(" "):
            key, value = top.groups()
            fm[key] = "" if value in (">-", ">", "|") else value.strip().strip('"')
        elif key and line.startswith(" "):
            fm[key] = (fm[key] + " " + line.strip()).strip()
    return fm, body


def _assert_before(case: unittest.TestCase, body: str, first: str, second: str) -> None:
    """Assert `first` occurs and its first occurrence precedes the first `second`."""
    i, j = body.find(first), body.find(second)
    case.assertNotEqual(i, -1, f"{first!r} missing")
    case.assertNotEqual(j, -1, f"{second!r} missing")
    case.assertLess(i, j, f"{first!r} must come before {second!r}")


class CommonShape(unittest.TestCase):
    def test_name_matches_dir(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                fm, _ = _skill(name)
                self.assertEqual(fm.get("name"), name)
                self.assertTrue(fm.get("description"))

    def test_under_500_lines(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                lines = (_SKILLS_DIR / name / "SKILL.md").read_text().count("\n")
                self.assertLess(lines, 500)

    def test_contribution_line(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                self.assertIn("Sources — trivia:", _skill(name)[1])

    def test_trivia_gate(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                self.assertIn("trivia-bootstrapped", _skill(name)[1])

    def test_skip_note_when_trivia_missing(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                self.assertIn("trivia unavailable", _skill(name)[1].lower())

    def test_no_hindsight(self):
        for name in ALL_SKILLS:
            with self.subTest(skill=name):
                text = (_SKILLS_DIR / name / "SKILL.md").read_text().lower()
                self.assertNotIn("hindsight", text)

    def test_repo_slug_from_common_dir(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                self.assertIn("--git-common-dir", _skill(name)[1])

    def test_no_private_names(self):
        for name in SKILLS:
            with self.subTest(skill=name):
                text = (_SKILLS_DIR / name / "SKILL.md").read_text().lower()
                for word in set(re.findall(r"[a-z0-9]+", text)):
                    digest = hashlib.sha256(word.encode()).hexdigest()
                    self.assertNotIn(digest, _PRIVATE_NAME_DIGESTS, word)


class WriteHandoff(unittest.TestCase):
    def setUp(self):
        self.fm, self.body = _skill("write-handoff")

    def test_pointer(self):
        self.assertIn('mnemonic = "<slug>/handoff"', self.body)

    def test_focus_update(self):
        self.assertIn("current-focus", self.body)

    def test_redact_before_memorize(self):
        _assert_before(self, self.body, "Redact", "memorize(")

    def test_destination_rule(self):
        for s in ("./tmp/", ".claude/relay/", "handoff-<yyyy-mm-dd>-<hhmm>.md"):
            self.assertIn(s, self.body)

    def test_template_sections(self):
        for s in ("## Task", "## State", "## Key decisions", "## Artifacts",
                  "## Verify state", "## Watch out for", "## For skill-aware agents"):
            self.assertIn(s, self.body)

    def test_points_at_read_handoff(self):
        self.assertIn("read-handoff", self.body)

    def test_explicit_only(self):
        self.assertIn("never", self.fm["description"].lower())


class ReadHandoff(unittest.TestCase):
    def setUp(self):
        self.fm, self.body = _skill("read-handoff")

    def test_locate_pointer_before_disk(self):
        _assert_before(self, self.body, 'recall("<slug>/handoff"', "./tmp/handoff-")

    def test_file_is_authority(self):
        low = self.body.lower()
        self.assertRegex(low, r"only if the file (it names )?exists|file must exist|file exists")
        self.assertIn("filename timestamp", low)

    def test_drift_check(self):
        self.assertIn("git log --oneline <handoff-sha>..HEAD", self.body)

    def test_invokes_recall_focus(self):
        self.assertIn("recall-focus", self.body)

    def test_cleanup(self):
        self.assertIn("consumed", self.body)
        self.assertIn("Delete the handoff file", self.body)


class RecallFocus(unittest.TestCase):
    def setUp(self):
        self.fm, self.body = _skill("recall-focus")

    def test_seed_recalls(self):
        self.assertIn('"<slug>/current-focus"', self.body)
        self.assertIn('"<slug>/conventions"', self.body)

    def test_probe(self):
        self.assertIn("full_text_search", self.body)

    def test_rate(self):
        self.assertIn("`rate`", self.body)

    def test_single_tag_rule(self):
        self.assertIn("One tag per", self.body)

    def test_verify_next_claims(self):
        self.assertIn("git fetch", self.body)
        self.assertIn("gh run list --commit", self.body)

    def test_plan_mode(self):
        self.assertIn("plan mode", self.body)


class StartSession(unittest.TestCase):
    """start-session runs recall-focus's recall half and still stops before planning."""

    def setUp(self):
        self.fm, self.body = _skill("start-session")

    def test_invokes_recall_focus_before_report(self):
        _assert_before(self, self.body, "session-mgmt:recall-focus", "### Phase 4")
        self.assertIn("recall-focus", self.fm["description"])

    def test_stops_before_step_6(self):
        self.assertIn("steps 1–5 only", self.body)
        self.assertIn("Stop before its step 6", self.body)

    def test_report_carries_sources_line(self):
        report = self.body[self.body.index("### Phase 4"):]
        self.assertIn("Sources — trivia:", report)


if __name__ == "__main__":
    unittest.main()
