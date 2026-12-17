"""Tests for review/skills/docs-drift/scripts/docs_inventory.py.

The inventory itself is printed for the skill to read; `--pr-url` is the
standalone setup that replaced the skill's shell prologue, so most of these
cover what it writes, what it leaves alone, and what it prints. Run with:

    python3 -m unittest discover review/tests
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

_SCRIPT = (Path(__file__).resolve().parents[1]
           / "skills" / "docs-drift" / "scripts" / "docs_inventory.py")
_spec = importlib.util.spec_from_file_location("docs_inventory", _SCRIPT)
docs_inventory = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(docs_inventory)

PR_URL = "https://github.com/acme/widgets/pull/42"

_FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
if [ -n "$FAKE_GH_FAIL" ]; then echo "$FAKE_GH_FAIL" >&2; exit 1; fi
case "$*" in
  *--name-only*) printf 'a.py\\nb.md\\n' ;;
  *) printf 'diff --git a/a.py b/a.py\\n' ;;
esac
"""


def _cli(argv, env=None):
    out, err = io.StringIO(), io.StringIO()
    with unittest.mock.patch.dict("os.environ", env or {}):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = docs_inventory.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _kv(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


class InventoryTest(unittest.TestCase):
    def test_prints_the_inventory_of_a_docs_tree(self):
        with tempfile.TemporaryDirectory() as td:
            adrs = Path(td) / "docs" / "adrs"
            adrs.mkdir(parents=True)
            (adrs / "0001-use-go.md").write_text("Status: Accepted\nSuperseded by 0002\n")
            (adrs / "README.md").write_text("| [0001](0001-use-go.md) | Use Go | Superseded |\n")
            (Path(td) / "README.md").write_text("# x\n")
            rc, out, _ = _cli(["--repo-root", td])
            self.assertEqual(rc, 0)
            inv = json.loads(out)
            self.assertTrue(inv["docs_dir_exists"])
            self.assertEqual(inv["adr_files"][0]["status"], "Accepted")
            self.assertEqual(inv["adr_index"][0]["status_cell"], "Superseded")
            self.assertEqual(inv["readme"], "README.md")
            self.assertIsNone(inv["changelog"])

    def test_a_bad_repo_root_is_exit_2(self):
        rc, out, err = _cli(["--repo-root", "/nonexistent/x"])
        self.assertEqual((rc, out), (2, ""))
        self.assertIn("not a directory", err)

    def test_output_dir_needs_pr_url(self):
        rc, _, err = _cli(["--output-dir", "/tmp/x"])
        self.assertEqual(rc, 2)
        self.assertIn("needs --pr-url", err)


class SetupRunTest(unittest.TestCase):
    """--pr-url: the standalone docs-drift Steps 0-1 in one command."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        root = Path(self.td.name)
        self.gh = root / "gh"
        self.gh.write_text(_FAKE_GH)
        self.gh.chmod(0o755)
        self.log = root / "gh.log"
        self.repo = root / "repo"
        (self.repo / "docs").mkdir(parents=True)
        self.out = root / "out"

    def setup_run(self, *extra, fail=""):
        env = {"FAKE_GH_LOG": str(self.log), "FAKE_GH_FAIL": fail}
        return _cli(["--pr-url", PR_URL, "--gh", str(self.gh), *extra], env)

    def test_writes_the_inventory_and_captures_the_pr(self):
        rc, out, _ = self.setup_run("--output-dir", str(self.out), "--repo-root", str(self.repo))
        self.assertEqual(rc, 0)
        kv = _kv(out)
        self.assertEqual(kv["pr_number"], "42")
        self.assertEqual(kv["output_dir"], str(self.out.resolve()))
        self.assertEqual(kv["repo_root"], str(self.repo.resolve()))
        self.assertEqual(kv["captured"], "true")
        inv = json.loads(Path(kv["inventory"]).read_text())
        self.assertTrue(inv["docs_dir_exists"])
        self.assertTrue((self.out / "pr.diff").read_text().startswith("diff --git"))
        self.assertEqual((self.out / "pr.files").read_text(), "a.py\nb.md\n")
        self.assertEqual(self.log.read_text().splitlines(),
                         [f"pr diff {PR_URL}", f"pr diff {PR_URL} --name-only"])

    def test_leaves_a_shared_capture_alone(self):
        """Under /review:review the passes share pr.diff; never rewrite it."""
        self.out.mkdir()
        (self.out / "pr.diff").write_text("shared\n")
        rc, out, _ = self.setup_run("--output-dir", str(self.out), "--repo-root", str(self.repo))
        self.assertEqual(rc, 0)
        self.assertEqual(_kv(out)["captured"], "false")
        self.assertEqual((self.out / "pr.diff").read_text(), "shared\n")
        self.assertFalse(self.log.exists())

    def test_an_empty_diff_is_recaptured(self):
        self.out.mkdir()
        (self.out / "pr.diff").write_text("")
        rc, out, _ = self.setup_run("--output-dir", str(self.out), "--repo-root", str(self.repo))
        self.assertEqual((rc, _kv(out)["captured"]), (0, "true"))

    def test_no_output_dir_makes_a_private_temp_dir(self):
        with unittest.mock.patch("tempfile.tempdir", self.td.name):
            rc, out, _ = self.setup_run("--repo-root", str(self.repo))
        self.assertEqual(rc, 0)
        made = Path(_kv(out)["output_dir"])
        self.assertTrue(made.name.startswith("pr-review-"))
        self.assertEqual(made.stat().st_mode & 0o777, 0o700)

    def test_repo_root_defaults_to_the_git_top_level(self):
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        sub = self.repo / "docs"
        old = os.getcwd()
        os.chdir(sub)
        try:
            rc, out, _ = self.setup_run("--output-dir", str(self.out))
        finally:
            os.chdir(old)
        self.assertEqual(rc, 0)
        self.assertEqual(_kv(out)["repo_root"], str(self.repo.resolve()))

    def test_git_toplevel_falls_back_to_cwd(self):
        with unittest.mock.patch("subprocess.run",
                                 return_value=subprocess.CompletedProcess([], 128, "", "")):
            self.assertEqual(docs_inventory.git_toplevel(), ".")
        with unittest.mock.patch("subprocess.run", side_effect=OSError("no git")):
            self.assertEqual(docs_inventory.git_toplevel(), ".")

    def test_a_gh_failure_is_exit_1(self):
        rc, out, err = self.setup_run("--output-dir", str(self.out),
                                      "--repo-root", str(self.repo), fail="HTTP 404")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("HTTP 404", err)
        rc, _, err = _cli(["--pr-url", PR_URL, "--gh", str(self.gh) + ".absent",
                           "--output-dir", str(self.out), "--repo-root", str(self.repo)])
        self.assertEqual(rc, 1)
        self.assertIn("gh pr diff", err)

    def test_a_silent_gh_failure_reports_its_exit(self):
        quiet = Path(self.td.name) / "quiet-gh"
        quiet.write_text("#!/bin/sh\nexit 3\n")
        quiet.chmod(0o755)
        rc, _, err = _cli(["--pr-url", PR_URL, "--gh", str(quiet),
                           "--output-dir", str(self.out), "--repo-root", str(self.repo)])
        self.assertEqual(rc, 1)
        self.assertIn("exit 3", err)

    def test_a_non_pr_url_or_bad_root_is_exit_2(self):
        rc, _, err = _cli(["--pr-url", "https://github.com/acme/widgets/issues/1"])
        self.assertEqual(rc, 2)
        self.assertIn("not a pull request URL", err)
        rc, out, _ = self.setup_run("--output-dir", str(self.out), "--repo-root", "/nonexistent/x")
        self.assertEqual((rc, out), (2, ""))


if __name__ == "__main__":
    unittest.main()
