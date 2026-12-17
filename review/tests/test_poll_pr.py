"""Tests for review/skills/monitor-pr/scripts/poll-pr.sh.

Runs the script against a fake `gh` on PATH, so no network is touched. Covers
what monitor-pr reads from the snapshot: the check buckets, the classification
of a failing Actions job's log, the bot/human thread split, and the `--out` file
that `findings_ledger.py append --from` reads. Run with:

    python3 -m unittest discover review/tests
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "skills" / "monitor-pr" / "scripts" / "poll-pr.sh"

_FAKE_GH = """#!%s
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\\n")
fx = json.loads(os.environ["FAKE_GH_FIXTURES"])
key = " ".join(args[:2])
if key == "repo view":
    print("acme/widgets")
elif key == "pr checks":
    print(json.dumps(fx["checks"]))
elif key == "pr view":
    print(json.dumps(fx["view"]))
elif key == "api graphql":
    print(json.dumps(fx["threads"]))
elif key == "run view":
    job = args[args.index("--job") + 1]
    log = fx["logs"].get(job)
    if log is None:
        sys.stderr.write("no such job\\n")
        sys.exit(1)
    sys.stdout.write(log)
else:
    sys.exit(9)
"""

FIXTURES = {
    "checks": [
        {"name": "lint", "bucket": "fail",
         "link": "https://github.com/acme/widgets/actions/runs/10/job/11"},
        {"name": "unit", "bucket": "fail",
         "link": "https://github.com/acme/widgets/actions/runs/10/job/12"},
        {"name": "vendor-ci", "bucket": "fail", "link": "https://ci.example/build/3"},
        {"name": "build", "bucket": "pending"},
        {"name": "docs", "bucket": "pass"},
    ],
    "view": {"state": "OPEN", "reviewDecision": "CHANGES_REQUESTED",
             "mergeStateStatus": "BLOCKED",
             "comments": [{"author": {"login": "dana"}, "body": "ping"}]},
    "threads": {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [
        {"id": "PRRT_bot", "isResolved": False, "isOutdated": False,
         "comments": {"nodes": [{"author": {"login": "claude[bot]"}, "path": "a.rs",
                                 "line": 5, "body": "**issue:** x"}]}},
        {"id": "PRRT_human", "isResolved": False, "isOutdated": True,
         "comments": {"nodes": [{"author": {"login": "dana"}, "path": "b.rs",
                                 "line": None, "originalLine": 9, "body": "why?"}]}},
    ]}}}}},
    # job 11 has a lint log; job 12's log cannot be read.
    "logs": {"11": "lint-plugin: 3 errors\n"},
}


class PollPrTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        root = Path(self.td.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(_FAKE_GH % sys.executable)
        gh.chmod(0o755)
        self.log = root / "gh.log"
        self.cwd = root / "repo"
        self.cwd.mkdir()

    def poll(self, *args, fixtures=FIXTURES, cwd=None):
        env = {
            **os.environ,
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "FAKE_GH_LOG": str(self.log),
            "FAKE_GH_FIXTURES": json.dumps(fixtures),
        }
        return subprocess.run(
            ["bash", str(_SCRIPT), *args], cwd=cwd or self.cwd, env=env,
            capture_output=True, text=True,
        )

    def test_snapshot_classifies_failing_actions_jobs(self):
        res = self.poll("42")
        self.assertEqual(res.returncode, 0, res.stderr)
        snap = json.loads(res.stdout)
        self.assertEqual(snap["repo"], "acme/widgets")
        failing = {c["name"]: c for c in snap["checks"]["failing"]}
        self.assertEqual(failing["lint"]["classification"]["fix_type"], "lint")
        # An unreadable log, or a check outside Actions, has no classification.
        self.assertNotIn("classification", failing["unit"])
        self.assertNotIn("classification", failing["vendor-ci"])
        self.assertEqual(snap["checks"]["pending"], [{"name": "build"}])
        self.assertEqual(snap["checks"]["passing"], 1)
        self.assertEqual([t["id"] for t in snap["threads"]["bot"]], ["PRRT_bot"])
        human = snap["threads"]["human"][0]
        self.assertEqual((human["id"], human["line"]), ("PRRT_human", 9))
        self.assertEqual(snap["issue_comments"][0]["author"], "dana")
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        run_views = [c for c in calls if c[:2] == ["run", "view"]]
        self.assertEqual(sorted(c[c.index("--job") + 1] for c in run_views), ["11", "12"])
        self.assertTrue(all("--log-failed" in c for c in run_views))

    def test_out_writes_the_same_snapshot_owner_only(self):
        out = Path(self.td.name) / "poll.json"
        res = self.poll("42", "--repo", "acme/widgets", "--out", str(out))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out.read_text()), json.loads(res.stdout))
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        calls = self.log.read_text()
        self.assertNotIn('"repo", "view"', calls)

    def test_out_into_a_missing_dir_fails(self):
        res = self.poll("42", "--out", str(Path(self.td.name) / "absent" / "poll.json"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("cannot write", res.stderr)

    def test_a_module_planted_in_the_working_directory_is_not_loaded(self):
        (self.cwd / "json.py").write_text("raise SystemExit('planted json loaded')\n")
        res = self.poll("42")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("planted", res.stderr)

    def test_bot_option_names_the_review_bot(self):
        res = self.poll("42", "--bot", "dana")
        self.assertEqual(res.returncode, 0, res.stderr)
        snap = json.loads(res.stdout)
        # "claude[bot]" still ends in [bot]; "dana" is now a bot too.
        self.assertEqual(sorted(t["id"] for t in snap["threads"]["bot"]),
                         ["PRRT_bot", "PRRT_human"])
        self.assertEqual(snap["threads"]["human"], [])
        self.assertTrue(snap["issue_comments"][0]["isBot"])

    def test_argument_errors(self):
        self.assertEqual(self.poll().returncode, 2)
        res = self.poll("42", "--bogus")
        self.assertEqual(res.returncode, 2)
        self.assertIn("unknown arg", res.stderr)
        res = self.poll("--help")
        self.assertEqual(res.returncode, 0)
        self.assertIn("--out FILE", res.stdout)


if __name__ == "__main__":
    unittest.main()
