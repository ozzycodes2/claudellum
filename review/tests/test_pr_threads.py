"""Tests for review/scripts/pr_threads.py finding-to-thread matching.

The risk this module carries is a *wrong* match: resolving a reviewer's thread
with an answer to a different finding. So most of these assert a refusal -- no
match on a different file, no match on file alone, no action on a tie -- rather
than a match. Run with:

    python3 -m unittest discover review/tests
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pr_threads.py"
_spec = importlib.util.spec_from_file_location("pr_threads", _SCRIPT)
pr_threads = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr_threads)

parse_threads = pr_threads.parse_threads
match = pr_threads.match
score = pr_threads.score


def gql(*threads):
    """Wrap thread nodes in the shape `gh api graphql` returns."""
    return {
        "data": {
            "repository": {
                "pullRequest": {"reviewThreads": {"nodes": list(threads)}}
            }
        }
    }


def thread(
    tid="PRRT_x",
    path="src/db.rs",
    line=88,
    body="**issue (blocking):** Swallowed error in the retry path `Critical`",
    resolved=False,
    outdated=False,
    author="reviewer",
    original_line=None,
):
    return {
        "id": tid,
        "isResolved": resolved,
        "isOutdated": outdated,
        "comments": {
            "nodes": [
                {
                    "author": {"login": author},
                    "path": path,
                    "line": line,
                    "originalLine": original_line if original_line is not None else line,
                    "body": body,
                    "databaseId": 4242,
                }
            ]
        },
    }


def finding(
    fid="F001",
    path="src/db.rs",
    line=88,
    title="Swallowed error in the retry path",
    status="committed",
    sha="abc1234",
    **extra,
):
    f = {
        "id": fid,
        "path": path,
        "line": line,
        "title": title,
        "status": status,
        "resolved_by_sha": sha,
    }
    f.update(extra)
    return f


def ledger(*findings):
    return {"findings": list(findings)}


class ParseTest(unittest.TestCase):
    def test_flattens_the_graphql_response(self):
        got = parse_threads(gql(thread()))
        self.assertEqual(len(got), 1)
        t = got[0]
        self.assertEqual(t["thread_id"], "PRRT_x")
        self.assertEqual(t["path"], "src/db.rs")
        self.assertEqual(t["comment_id"], 4242)
        self.assertTrue(t["from_review"])
        self.assertEqual(t["label"], "issue")

    def test_recognises_a_review_comment_by_its_conventional_marker(self):
        """Attribution must not depend on who posted the review."""
        for body, expected in [
            ("**issue (blocking):** Something", True),
            ("**nitpick:** Something", True),
            ("> [!CAUTION]\n> **issue (blocking):** Something", True),
            ("**suggestion (non-blocking):** Something", True),
            ("Can you explain this?", False),
            ("**Note:** not a conventional label", False),
            ("LGTM", False),
        ]:
            got = parse_threads(gql(thread(body=body)))[0]
            self.assertEqual(got["from_review"], expected, body)

    def test_subject_is_extracted_from_the_marker(self):
        got = parse_threads(gql(thread()))[0]
        self.assertTrue(got["subject"].startswith("Swallowed error in the retry path"))

    def test_an_empty_or_malformed_response_yields_no_threads(self):
        self.assertEqual(parse_threads({}), [])
        self.assertEqual(parse_threads({"data": None}), [])
        self.assertEqual(parse_threads(gql()), [])

    def test_a_thread_with_no_comments_does_not_crash(self):
        got = parse_threads(gql({"id": "PRRT_y", "comments": {"nodes": []}}))
        self.assertEqual(len(got), 1)
        self.assertFalse(got[0]["from_review"])


class ScoreTest(unittest.TestCase):
    def test_same_file_line_and_title_scores_highest(self):
        s = score(finding(), parse_threads(gql(thread()))[0])
        self.assertIsNotNone(s)
        self.assertGreaterEqual(s[0], 3)
        self.assertIn("line", s[1])
        self.assertIn("title", s[1])

    def test_a_different_file_never_matches(self):
        t = parse_threads(gql(thread(path="src/other.rs")))[0]
        self.assertIsNone(score(finding(path="src/db.rs"), t))

    def test_same_file_alone_is_not_enough(self):
        """File-only matching would pair two unrelated findings in a long file."""
        t = parse_threads(gql(thread(line=10, body="**issue:** Totally other problem")))[0]
        self.assertIsNone(score(finding(line=900, title="Unrelated finding here"), t))

    def test_a_resolved_thread_is_never_matched(self):
        t = parse_threads(gql(thread(resolved=True)))[0]
        self.assertIsNone(score(finding(), t))

    def test_a_non_review_thread_is_never_matched(self):
        t = parse_threads(gql(thread(body="Please explain this line")))[0]
        self.assertIsNone(score(finding(), t))

    def test_a_finding_with_no_path_never_matches(self):
        t = parse_threads(gql(thread()))[0]
        self.assertIsNone(score(finding(path=None, line=None), t))

    def test_title_alone_matches_when_the_line_moved(self):
        t = parse_threads(gql(thread(line=140, original_line=140)))[0]
        s = score(finding(line=88), t)
        self.assertIsNotNone(s)
        self.assertEqual(s[1], "title")

    def test_original_line_matches_after_the_code_shifted(self):
        t = parse_threads(gql(thread(line=200, original_line=88, body="**issue:** Other text")))[0]
        s = score(finding(title="x"), t)
        self.assertIsNotNone(s)
        self.assertIn("line", s[1])

    def test_an_outdated_thread_ranks_below_a_live_one(self):
        live = score(finding(), parse_threads(gql(thread()))[0])
        stale = score(finding(), parse_threads(gql(thread(outdated=True)))[0])
        self.assertLess(stale[0], live[0])


class MatchTest(unittest.TestCase):
    def test_a_committed_finding_is_replied_to_and_resolved(self):
        got = match(ledger(finding()), parse_threads(gql(thread())))
        self.assertEqual(len(got["matched"]), 1)
        m = got["matched"][0]
        self.assertEqual(m["action"], "reply+resolve")
        self.assertEqual(m["thread_id"], "PRRT_x")
        self.assertEqual(m["resolved_by_sha"], "abc1234")
        self.assertEqual(m["confidence"], "high")

    def test_a_deferred_finding_is_replied_to_but_left_unresolved(self):
        """Resolving a deferral would bury the finding that most needs a human."""
        f = finding(
            status="deferred",
            sha=None,
            deferral={"decision_needed": "Outbox table, CDC, or accept the window?"},
        )
        got = match(ledger(f), parse_threads(gql(thread())))
        m = got["matched"][0]
        self.assertEqual(m["action"], "reply")
        self.assertEqual(m["decision_needed"], "Outbox table, CDC, or accept the window?")

    def test_an_open_finding_is_not_acknowledged(self):
        got = match(ledger(finding(status="open")), parse_threads(gql(thread())))
        self.assertEqual(got["matched"], [])

    def test_a_tie_is_reported_ambiguous_and_acted_on_by_neither(self):
        a = finding("F001", line=88, title="Same title here")
        b = finding("F002", line=88, title="Same title here")
        got = match(ledger(a, b), parse_threads(gql(thread(body="**issue:** Same title here"))))
        self.assertEqual(got["matched"], [])
        self.assertEqual(len(got["ambiguous"]), 1)
        self.assertEqual(got["ambiguous"][0]["candidates"], ["F001", "F002"])

    def test_one_thread_is_used_by_at_most_one_finding(self):
        a = finding("F001", line=88, title="Swallowed error in the retry path")
        b = finding("F002", line=99, title="Swallowed error in the retry path elsewhere")
        got = match(ledger(a, b), parse_threads(gql(thread())))
        self.assertEqual(len(got["matched"]), 1)
        self.assertEqual(len({m["thread_id"] for m in got["matched"]}), 1)

    def test_an_already_acknowledged_finding_is_skipped(self):
        """Guards against replying twice to one reviewer across runs."""
        f = finding(acknowledged=[{"thread_id": "PRRT_x", "action": "reply+resolve"}])
        got = match(ledger(f), parse_threads(gql(thread())))
        self.assertEqual(got["matched"], [])
        self.assertEqual(got["unmatched_findings"], [])

    def test_a_pathless_finding_is_reported_as_no_path(self):
        f = finding("F009", path=None, line=None, title="clippy failed")
        got = match(ledger(f), parse_threads(gql(thread())))
        self.assertEqual(got["matched"], [])
        self.assertEqual(got["unmatched_findings"][0]["reason"], "no-path")

    def test_a_finding_with_a_path_but_no_thread_is_distinguished(self):
        f = finding("F009", path="src/elsewhere.rs", title="Something else entirely")
        got = match(ledger(f), parse_threads(gql(thread())))
        self.assertEqual(got["unmatched_findings"][0]["reason"], "no-matching-thread")

    def test_unanswered_review_threads_are_surfaced(self):
        got = match(ledger(finding()), parse_threads(gql(thread(), thread(tid="PRRT_z", path="a.rs", line=1, body="**issue:** Unrelated"))))
        self.assertEqual(len(got["matched"]), 1)
        self.assertEqual([u["thread_id"] for u in got["unmatched_threads"]], ["PRRT_z"])

    def test_resolved_threads_are_not_reported_as_unanswered(self):
        got = match(ledger(), parse_threads(gql(thread(resolved=True))))
        self.assertEqual(got["unmatched_threads"], [])

    def test_low_confidence_is_flagged_rather_than_hidden(self):
        t = parse_threads(gql(thread(line=500, original_line=500, body="**issue:** Swallowed error in the retry")))[0]
        got = match(ledger(finding(line=88, title="Swallowed error in the retry")), [t])
        self.assertEqual(got["matched"][0]["confidence"], "low")



# A fake gh: logs each call's argv as one JSON line, then answers from the
# response file named for the operation the query performs.
_FAKE_GH = """#!%s
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as fh:
    fh.write(json.dumps(args) + "\\n")
query = next((a for a in args if a.startswith("query=")), "")
op = ("reply" if "addPullRequestReviewThreadReply" in query
      else "resolve" if "resolveReviewThread" in query else "threads")
spec = json.loads(os.environ.get("FAKE_GH_" + op.upper(), "{}"))
sys.stdout.write(spec.get("out", ""))
sys.stderr.write(spec.get("err", ""))
sys.exit(spec.get("rc", 0))
"""


class GhCommandsTest(unittest.TestCase):
    """match --pr-url, reply and resolve: the gh calls the skills no longer pipe."""

    PR_URL = "https://github.com/acme/widgets/pull/42"

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        root = Path(self.td.name)
        self.gh = root / "gh"
        self.gh.write_text(_FAKE_GH % sys.executable)
        self.gh.chmod(0o755)
        self.log = root / "gh.log"
        self.env = {"FAKE_GH_LOG": str(self.log)}

    def respond(self, op, out=None, rc=0, err=""):
        body = out if isinstance(out, str) else json.dumps(out or {})
        self.env["FAKE_GH_" + op.upper()] = json.dumps({"out": body, "rc": rc, "err": err})

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.dict("os.environ", self.env):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = pr_threads.main([argv[0], "--gh", str(self.gh), *argv[1:]])
        return rc, out.getvalue(), err.getvalue()

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_match_fetches_the_threads_itself(self):
        self.respond("threads", gql(thread()))
        led = Path(self.td.name) / "ledger.json"
        led.write_text(json.dumps(ledger(finding())))
        rc, out, _ = self.cli("match", "--ledger", str(led), "--pr-url", self.PR_URL, "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["matched"][0]["thread_id"], "PRRT_x")
        (call,) = self.calls()
        self.assertEqual(call[:2], ["api", "graphql"])
        self.assertIn("owner=acme", call)
        self.assertIn("repo=widgets", call)
        self.assertIn("pr=42", call)
        self.assertEqual(call[call.index("pr=42") - 1], "-F")

    def test_match_reports_a_fetch_failure(self):
        led = Path(self.td.name) / "ledger.json"
        led.write_text(json.dumps(ledger()))
        self.respond("threads", rc=1, err="HTTP 401")
        rc, out, err = self.cli("match", "--ledger", str(led), "--pr-url", self.PR_URL)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("HTTP 401", err)
        rc, _, err = self.cli("match", "--ledger", str(led), "--pr-url", "https://x/issues/1")
        self.assertEqual(rc, 1)
        self.assertIn("not a PR URL", err)

    def test_reply_then_resolve(self):
        self.respond("reply", {"data": {"addPullRequestReviewThreadReply": {
            "comment": {"url": "https://github.com/c/1"}}}})
        self.respond("resolve", {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})
        body = Path(self.td.name) / "reply.md"
        body.write_text("Fixed in `abc` -- it's `true` now.\n")
        rc, out, _ = self.cli("reply", "--thread", "PRRT_x", "--body-file", str(body), "--resolve")
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), ["url=https://github.com/c/1", "resolved=true"])
        reply, resolve = self.calls()
        # The body goes as a raw string: -f, never -F, which would coerce it.
        i = reply.index("b=Fixed in `abc` -- it's `true` now.")
        self.assertEqual(reply[i - 1], "-f")
        self.assertIn("t=PRRT_x", reply)
        self.assertIn("id=PRRT_x", resolve)

    def test_reply_without_resolve_leaves_the_thread_open(self):
        self.respond("reply", {"data": {"addPullRequestReviewThreadReply": {
            "comment": {"url": "https://github.com/c/2"}}}})
        rc, out, _ = self.cli("reply", "--thread", "PRRT_x", "--body", "Needs a decision")
        self.assertEqual(rc, 0)
        self.assertEqual(out, "url=https://github.com/c/2\n")
        self.assertEqual(len(self.calls()), 1)

    def test_a_failed_reply_never_resolves(self):
        for spec in ({"rc": 1, "err": "boom"},
                     {"out": json.dumps({"errors": [{"message": "nope"}]})},
                     {"out": "not json"}):
            self.log.unlink(missing_ok=True)
            self.env["FAKE_GH_REPLY"] = json.dumps(spec)
            rc, out, err = self.cli("reply", "--thread", "PRRT_x", "--body", "x", "--resolve")
            self.assertEqual(rc, 1)
            self.assertEqual(out, "")
            self.assertIn("reply not posted", err)
            self.assertEqual(len(self.calls()), 1)

    def test_a_failed_resolve_after_a_reply_is_reported(self):
        self.respond("reply", {"data": {"addPullRequestReviewThreadReply": {
            "comment": {"url": "u"}}}})
        self.respond("resolve", rc=1, err="forbidden")
        rc, out, err = self.cli("reply", "--thread", "PRRT_x", "--body", "x", "--resolve")
        self.assertEqual(rc, 1)
        self.assertEqual(out.splitlines(), ["url=u", "resolved=false"])
        self.assertIn("replied, but resolving failed", err)
        self.respond("resolve", {"data": {"resolveReviewThread": {"thread": {"isResolved": False}}}})
        rc, out, _ = self.cli("reply", "--thread", "PRRT_x", "--body", "x", "--resolve")
        self.assertEqual(rc, 1)
        self.assertIn("resolved=false", out)

    def test_an_empty_or_unreadable_body_posts_nothing(self):
        empty = Path(self.td.name) / "empty.md"
        empty.write_text("\n")
        for args in (("--body-file", str(empty)), ("--body-file", str(empty) + ".absent"),
                     ("--body", "  ")):
            rc, _, err = self.cli("reply", "--thread", "PRRT_x", *args)
            self.assertEqual(rc, 2)
            self.assertTrue(err)
        self.assertEqual(self.calls(), [])

    def test_resolve(self):
        self.respond("resolve", {"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})
        rc, out, _ = self.cli("resolve", "--thread", "PRRT_x")
        self.assertEqual((rc, out), (0, "resolved=true\n"))
        self.respond("resolve", {"data": {"resolveReviewThread": None}})
        rc, out, _ = self.cli("resolve", "--thread", "PRRT_x")
        self.assertEqual((rc, out), (1, "resolved=false\n"))
        self.respond("resolve", out="", rc=2)
        rc, out, err = self.cli("resolve", "--thread", "PRRT_x")
        self.assertEqual((rc, out), (1, "resolved=false\n"))
        self.assertIn("exit 2", err)

    def test_a_missing_gh_is_an_error(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = pr_threads.main(["resolve", "--thread", "T", "--gh", str(self.gh) + ".absent"])
        self.assertEqual(rc, 1)
        self.assertIn("gh api graphql", err.getvalue())

    def test_default_gh_honors_review_gh(self):
        with unittest.mock.patch.dict("os.environ", {"REVIEW_GH": "/opt/gh"}):
            self.assertEqual(pr_threads._default_gh(), "/opt/gh")
        with unittest.mock.patch.dict("os.environ", {"REVIEW_GH": ""}):
            self.assertEqual(pr_threads._default_gh(), "gh")


if __name__ == "__main__":
    unittest.main()
