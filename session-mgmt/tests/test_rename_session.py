"""Tests for session-mgmt/skills/start-session/scripts/rename-session.py.

The script is driven as a subprocess with HOME pointed at a temp tree, which is
how the skill invokes it and the only way to exercise the `~` expansion that
decides which files it touches. Run with:

    python3 session-mgmt/tests/test_rename_session.py

`unittest discover` does not work on this directory: it has no __init__.py, and
Python refuses a start directory that is not importable.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "skills" / "start-session" / "scripts" / "rename-session.py"
)

_SID = "97cffcd7-3996-4a4c-82c4-26c083a5cb58"


class RenameSessionTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.projects = self.home / ".claude" / "projects" / "-Users-someone-repo"
        self.projects.mkdir(parents=True)
        self.sessions = self.home / ".claude" / "sessions"
        self.sessions.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)

        # A fake `ps` keeps the script away from the real terminal running the
        # tests; by default it reports no process, so no title is written.
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.fake_ps("")

    def fake_ps(self, output):
        ps = self.bin / "ps"
        ps.write_text(f"#!/bin/sh\nprintf '%s' '{output}'\n")
        ps.chmod(0o755)

    def run_script(self, *args):
        """Return (returncode, stdout) with HOME pointed at this test's tree."""
        proc = subprocess.run(
            ["python3", str(_SCRIPT), *args],
            capture_output=True, text=True, check=False,
            env={"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin"},
        )
        self.assertEqual(proc.stderr, "")
        return proc.returncode, proc.stdout

    def write_transcript(self, body=""):
        p = self.projects / f"{_SID}.jsonl"
        p.write_text(body)
        return p

    def write_pid_file(self, filename="12345.json", **fields):
        p = self.sessions / filename
        p.write_text(json.dumps(fields))
        return p

    def test_title_records_land_in_the_matching_transcript(self):
        t = self.write_transcript()
        rc, out = self.run_script(_SID, "ABC-123")
        self.assertEqual(rc, 0)
        self.assertIn("renamed session -> ABC-123", out)
        records = [json.loads(line) for line in t.read_text().splitlines()]
        self.assertEqual(
            [(r["type"], r.get("customTitle") or r.get("agentName")) for r in records],
            [("custom-title", "ABC-123"), ("agent-name", "ABC-123")],
        )
        self.assertTrue(all(r["sessionId"] == _SID for r in records))

    def test_existing_transcript_content_survives(self):
        """The session is still writing this file; a rewrite would eat its history."""
        t = self.write_transcript('{"type":"user","content":"hello"}\n')
        self.run_script(_SID, "scratch")
        self.assertTrue(t.read_text().startswith('{"type":"user","content":"hello"}\n'))

    def test_other_sessions_transcripts_are_untouched(self):
        other = self.projects / "11111111-2222-3333-4444-555555555555.jsonl"
        other.write_text("")
        self.write_transcript()
        self.run_script(_SID, "scratch")
        self.assertEqual(other.read_text(), "")

    def test_no_transcript_skips_without_failing(self):
        rc, out = self.run_script(_SID, "scratch")
        self.assertEqual(rc, 0)
        self.assertIn("no transcript file matched", out)

    def test_pid_file_for_this_session_is_mirrored(self):
        self.write_transcript()
        p = self.write_pid_file(sessionId=_SID, name="old")
        rc, out = self.run_script(_SID, "ABC-123")
        self.assertEqual(rc, 0)
        self.assertIn("mirrored into the live pid file", out)
        self.assertEqual(json.loads(p.read_text())["name"], "ABC-123")

    def test_another_sessions_pid_file_is_left_alone(self):
        self.write_transcript()
        theirs = self.write_pid_file("999.json", sessionId="someone-else", name="theirs")
        _, out = self.run_script(_SID, "ABC-123")
        self.assertNotIn("mirrored", out)
        self.assertEqual(json.loads(theirs.read_text())["name"], "theirs")

    def test_unparseable_pid_file_does_not_stop_the_mirror(self):
        self.write_transcript()
        (self.sessions / "corrupt.json").write_text("{not json")
        mine = self.write_pid_file(sessionId=_SID)
        _, out = self.run_script(_SID, "ABC-123")
        self.assertIn("mirrored into the live pid file", out)
        self.assertEqual(json.loads(mine.read_text())["name"], "ABC-123")

    def test_missing_arguments_skip_rather_than_fail(self):
        for args in ((), (_SID,), (_SID, ""), ("", "name"), (_SID, "name", "extra")):
            with self.subTest(args=args):
                rc, out = self.run_script(*args)
                self.assertEqual(rc, 0)
                self.assertIn("skipping rename", out)

    def test_tab_title_is_written_to_the_ancestor_terminal(self):
        tty = self.home / "tty"
        tty.write_text("")
        self.fake_ps(f"1 {tty}")
        self.write_transcript()
        _, out = self.run_script(_SID, "ABC-123")
        self.assertIn(f"set terminal tab title on {tty}", out)
        self.assertEqual(tty.read_text(), "\033]2;ABC-123\007")

    def test_no_terminal_leaves_the_title_alone(self):
        self.write_transcript()
        _, out = self.run_script(_SID, "ABC-123")
        self.assertIn("tab title unchanged", out)


def _load_script():
    spec = importlib.util.spec_from_file_location("rename_session", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TabTitleTest(unittest.TestCase):
    mod = _load_script()

    def test_walks_up_to_the_first_ancestor_with_a_tty(self):
        tree = {500: (400, "??"), 400: (300, "ttys010"), 300: (1, "ttys999")}
        self.assertEqual(self.mod.ancestor_tty(500, tree.get), "/dev/ttys010")

    def test_linux_style_tty_names_get_a_dev_prefix(self):
        self.assertEqual(self.mod.ancestor_tty(9, {9: (1, "pts/3")}.get), "/dev/pts/3")

    def test_no_tty_anywhere_returns_none(self):
        tree = {500: (400, "?"), 400: (1, "??")}
        self.assertIsNone(self.mod.ancestor_tty(500, tree.get))

    def test_vanished_process_returns_none(self):
        self.assertIsNone(self.mod.ancestor_tty(500, {}.get))

    def test_parent_cycle_terminates(self):
        tree = {500: (400, "??"), 400: (500, "??")}
        self.assertIsNone(self.mod.ancestor_tty(500, tree.get))

    def test_real_ps_resolves_this_process(self):
        row = self.mod._ps(os.getpid())
        self.assertIsNotNone(row)
        self.assertEqual(row[0], os.getppid())

    def test_real_ps_on_missing_pid_returns_none(self):
        self.assertIsNone(self.mod._ps(2**22 + 12345))

    def test_title_is_written_as_osc2_without_control_chars(self):
        with tempfile.NamedTemporaryFile("r", delete=False) as f:
            self.addCleanup(os.unlink, f.name)
            self.assertTrue(self.mod.set_tab_title("ABC-123\033\007", f.name))
            self.assertEqual(Path(f.name).read_text(), "\033]2;ABC-123\007")

    def test_unwritable_tty_returns_false(self):
        self.assertFalse(self.mod.set_tab_title("x", "/nonexistent/tty"))


if __name__ == "__main__":
    unittest.main()
