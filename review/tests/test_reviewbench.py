"""Tests for review/scripts/reviewbench.py.

An offline run has no second chance: a malformed findings file, a wrong head
SHA or a path the judge cannot match fails the pull request outright. The cases
that matter are the ones that would ship such a file silently -- payload shapes
the passes actually emit, paths with prefixes, ranges past the end of the file,
duplicates across passes, and output that has to be capped. Run with:

    python3 -m unittest discover review/tests
"""
import importlib.util
import io
import json
import tempfile
import unittest
import unittest.mock
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reviewbench.py"
_spec = importlib.util.spec_from_file_location("reviewbench", _SCRIPT)
reviewbench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reviewbench)

HEAD = "16a54f0f85a9091f220418850eac6b4122782be5"
BASE = "ea0385c7349bbaee04456c57bf0ec3f217d63532"

DIFF = """\
diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -10,3 +10,4 @@ def handler(req):
     ctx = build(req)
-    token = req.get("token")
+    token = req.headers["token"]
+    audit(token)
     return dispatch(ctx, token)
diff --git a/docs/old.md b/docs/old.md
deleted file mode 100644
index 3333333..0000000
--- a/docs/old.md
+++ /dev/null
@@ -1,2 +0,0 @@
-gone
-too
diff --git a/src/new.py b/src/new.py
new file mode 100644
index 0000000..4444444
--- /dev/null
+++ b/src/new.py
@@ -0,0 +1,2 @@
+x = 1
+y = 2
diff --git a/a.txt b/b.txt
similarity index 100%
rename from a.txt
rename to b.txt
"""

PR_JSON = {
    "repo": "https://github.com/owner/repo",
    "pr_number": 7,
    "base": BASE,
    "head": HEAD,
    "nwo": "owner/repo",
    "title": "fix: guard tokens",
    "body": "Body text",
}


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TestDiffFiles(unittest.TestCase):
    def test_lists_every_touched_file_once_in_order(self):
        files = reviewbench.diff_files(DIFF)
        self.assertEqual(
            [f["path"] for f in files], ["src/app.py", "docs/old.md", "src/new.py", "b.txt"]
        )

    def test_counts_additions_and_deletions_per_file(self):
        files = {f["path"]: f for f in reviewbench.diff_files(DIFF)}
        self.assertEqual((files["src/app.py"]["additions"], files["src/app.py"]["deletions"]), (2, 1))
        self.assertEqual((files["docs/old.md"]["additions"], files["docs/old.md"]["deletions"]), (0, 2))
        self.assertEqual((files["src/new.py"]["additions"], files["src/new.py"]["deletions"]), (2, 0))
        self.assertEqual((files["b.txt"]["additions"], files["b.txt"]["deletions"]), (0, 0))

    def test_empty_diff_has_no_files(self):
        self.assertEqual(reviewbench.diff_files(""), [])


class TestPrView(unittest.TestCase):
    def test_matches_the_gh_pr_view_fields_the_passes_read(self):
        view = reviewbench.pr_view(PR_JSON, reviewbench.diff_files(DIFF))
        self.assertEqual(view["number"], 7)
        self.assertEqual(view["title"], "fix: guard tokens")
        self.assertEqual(view["body"], "Body text")
        self.assertEqual(view["url"], "https://github.com/owner/repo/pull/7")
        self.assertEqual(view["headRefOid"], HEAD)
        self.assertEqual(view["baseRefName"], BASE)
        self.assertEqual(view["headRefName"], HEAD)
        self.assertEqual(view["state"], "OPEN")
        self.assertEqual((view["additions"], view["deletions"]), (4, 3))
        self.assertEqual(len(view["files"]), 4)
        self.assertEqual(view["commits"], [])

    def test_builds_url_from_nwo_when_repo_is_not_a_url(self):
        pr = dict(PR_JSON, repo="/work/repo")
        self.assertEqual(reviewbench.pr_url(pr), "https://github.com/owner/repo/pull/7")

    def test_null_body_becomes_empty_string(self):
        view = reviewbench.pr_view(dict(PR_JSON, body=None, title=None), [])
        self.assertEqual((view["title"], view["body"]), ("", ""))


class TestCapture(unittest.TestCase):
    def test_writes_the_three_inputs_and_prints_the_pr_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            diff = _write(tmp / "in" / "diff.patch", DIFF)
            pr = _write(tmp / "in" / "pr.json", json.dumps(PR_JSON))
            out = tmp / "session"
            stdout = io.StringIO()
            with unittest.mock.patch("sys.stdout", stdout):
                rc = reviewbench.main(
                    ["capture", "--diff", str(diff), "--pr-json", str(pr), "--out-dir", str(out)]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(stdout.getvalue().strip(), "https://github.com/owner/repo/pull/7")
            self.assertEqual((out / "pr.diff").read_text(), DIFF)
            self.assertEqual(
                (out / "pr.files").read_text().splitlines(),
                ["src/app.py", "docs/old.md", "src/new.py", "b.txt"],
            )
            view = json.loads((out / "pr-view.json").read_text())
            self.assertEqual(view["headRefOid"], HEAD)


class TestNormalizePath(unittest.TestCase):
    def test_strips_diff_and_dot_prefixes(self):
        self.assertEqual(reviewbench.normalize_path("b/src/app.py", None), "src/app.py")
        self.assertEqual(reviewbench.normalize_path("./src/app.py", None), "src/app.py")
        self.assertEqual(reviewbench.normalize_path("src\\win\\x.py", None), "src/win/x.py")

    def test_strips_an_absolute_repo_root(self):
        self.assertEqual(
            reviewbench.normalize_path("/work/repo/src/app.py", "/work/repo"), "src/app.py"
        )

    def test_keeps_a_real_b_directory_when_it_exists_in_the_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(Path(tmp) / "b" / "x.py", "1\n")
            self.assertEqual(reviewbench.normalize_path("b/x.py", tmp), "b/x.py")

    def test_empty_path_is_none(self):
        self.assertIsNone(reviewbench.normalize_path("", None))
        self.assertIsNone(reviewbench.normalize_path(None, None))


class TestConvert(unittest.TestCase):
    def _payload(self, *findings, title="Code Review Results (2 Passes)"):
        return {"sections": [{"title": title, "findings": list(findings)}]}

    def test_converts_a_bug_finder_shaped_finding(self):
        payload = self._payload(
            {
                "severity": "high",
                "path": "src/app.py",
                "start_line": 11,
                "line": 12,
                "title": "Token read without presence check",
                "body": "`req.headers[\"token\"]` raises KeyError when the header is absent.",
                "suggestion": "Use `req.headers.get`.",
            }
        )
        [f] = reviewbench.convert(payload, agent="bot")
        self.assertEqual(f["file"], "src/app.py")
        self.assertEqual((f["start_line"], f["end_line"]), (11, 12))
        self.assertEqual(f["producer"], "bot")
        self.assertIn("Token read without presence check", f["message"])
        self.assertIn("KeyError", f["message"])
        self.assertIn("Use `req.headers.get`.", f["message"])

    def test_accepts_the_qr_and_security_field_names(self):
        payload = self._payload(
            {"file": "src/app.py", "line": "12", "end_line": 14, "description": "Leaks token.", "fix": "Redact."},
            {"path": "src/app.py", "line_start": 3, "line_end": 4, "message": "Unbounded loop."},
            {"path": "src/app.py", "lines": "20-22", "title": "Range given as text"},
        )
        got = reviewbench.convert(payload, agent="bot")
        self.assertEqual([(f["start_line"], f["end_line"]) for f in got], [(12, 14), (3, 4), (20, 22)])
        self.assertIn("Leaks token.", got[0]["message"])
        self.assertIn("Redact.", got[0]["message"])

    def test_swaps_a_reversed_range(self):
        [f] = reviewbench.convert(
            self._payload({"path": "a.py", "start_line": 9, "line": 5, "title": "t"}), agent="bot"
        )
        self.assertEqual((f["start_line"], f["end_line"]), (5, 9))

    def test_drops_findings_without_a_location_or_text(self):
        payload = self._payload(
            {"title": "General finding, no path"},
            {"path": "a.py", "title": "No line"},
            {"path": "a.py", "line": 0, "title": "Line zero"},
            {"path": "a.py", "line": 3},
            "not a dict",
        )
        self.assertEqual(reviewbench.convert(payload, agent="bot"), [])

    def test_deduplicates_the_same_issue_reported_by_two_passes(self):
        one = {"path": "a.py", "line": 3, "title": "Same thing", "body": "x", "severity": "medium"}
        two = dict(one, severity="critical", body="longer explanation")
        payload = {
            "sections": [
                {"title": "Code Review Results (2 Passes)", "findings": [one]},
                {"title": "Security Analysis", "findings": [two]},
            ]
        }
        [f] = reviewbench.convert(payload, agent="bot")
        self.assertIn("longer explanation", f["message"])

    def test_orders_by_severity_and_caps(self):
        payload = self._payload(
            {"path": "a.py", "line": 1, "title": "low one", "severity": "low"},
            {"path": "a.py", "line": 2, "title": "critical one", "severity": "critical"},
            {"path": "a.py", "line": 3, "title": "medium one", "severity": "medium"},
            {"path": "a.py", "line": 4, "title": "high one", "severity": "high"},
            {"path": "a.py", "line": 5, "title": "unknown one", "severity": "weird"},
        )
        got = reviewbench.convert(payload, agent="bot", limit=3)
        self.assertEqual(
            [f["message"].split(":")[0] for f in got], ["critical one", "high one", "medium one"]
        )

    def test_strips_the_found_by_prefix_and_collapses_whitespace(self):
        [f] = reviewbench.convert(
            self._payload({"path": "a.py", "line": 1, "title": "[Found by 2/2 models] Race", "body": "a\n\n  b"}),
            agent="bot",
        )
        self.assertEqual(f["message"], "Race: a b")

    def test_truncates_an_overlong_message(self):
        [f] = reviewbench.convert(
            self._payload({"path": "a.py", "line": 1, "title": "t", "body": "x" * 5000}), agent="bot"
        )
        self.assertLessEqual(len(f["message"]), reviewbench.MAX_MESSAGE)
        self.assertTrue(f["message"].endswith("..."))

    def test_clamps_to_the_file_at_head_and_drops_missing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            _write(Path(tmp) / "src" / "a.py", "1\n2\n3\n")
            payload = self._payload(
                {"path": "src/a.py", "start_line": 2, "line": 40, "title": "runs past the end"},
                {"path": "src/a.py", "line": 90, "title": "starts past the end"},
                {"path": "src/gone.py", "line": 1, "title": "not at head"},
                {"path": "src", "line": 1, "title": "a directory"},
            )
            got = reviewbench.convert(payload, agent="bot", repo=tmp)
        self.assertEqual([(f["file"], f["start_line"], f["end_line"]) for f in got], [("src/a.py", 2, 3)])

    def test_ignores_sections_without_findings(self):
        payload = {"sections": [{"title": "Change Analysis", "body": "x"}, {"findings": None}]}
        self.assertEqual(reviewbench.convert(payload, agent="bot"), [])

    def test_accepts_a_bare_findings_document(self):
        got = reviewbench.convert({"findings": [{"path": "a.py", "line": 1, "title": "t"}]}, agent="bot")
        self.assertEqual(len(got), 1)


class TestValidate(unittest.TestCase):
    def _doc(self, **over):
        doc = {
            "pr": {"repo": "https://github.com/owner/repo", "pr_number": 7, "base": BASE, "head": HEAD},
            "agent": "bot",
            "findings": [
                {"file": "a.py", "start_line": 1, "end_line": 2, "message": "m", "producer": "bot"}
            ],
        }
        doc.update(over)
        return doc

    def test_a_well_formed_document_has_no_errors(self):
        self.assertEqual(reviewbench.validate(self._doc(), head=HEAD, pr_number=7), [])

    def test_flags_a_wrong_head_and_pr_number(self):
        errors = reviewbench.validate(self._doc(), head="0" * 40, pr_number=8)
        self.assertEqual(len(errors), 2)

    def test_flags_bad_finding_fields(self):
        bad = [
            {"file": "./a.py", "start_line": 1, "end_line": 1, "message": "m", "producer": "bot"},
            {"file": "/abs.py", "start_line": 1, "end_line": 1, "message": "m", "producer": "bot"},
            {"file": "a.py", "start_line": 3, "end_line": 1, "message": "m", "producer": "bot"},
            {"file": "a.py", "start_line": True, "end_line": 1, "message": "m", "producer": "bot"},
            {"file": "a.py", "start_line": 1, "end_line": 1, "message": " ", "producer": "bot"},
            {"file": "a.py", "start_line": 1, "end_line": 1, "message": "m", "producer": "other"},
            "nope",
        ]
        errors = reviewbench.validate(self._doc(findings=bad), head=HEAD, pr_number=7)
        self.assertEqual(len(errors), len(bad))

    def test_flags_missing_structure(self):
        self.assertTrue(reviewbench.validate([], head=HEAD, pr_number=7))
        self.assertTrue(reviewbench.validate({"pr": {}, "findings": {}}, head=HEAD, pr_number=7))
        self.assertTrue(reviewbench.validate(self._doc(agent=""), head=HEAD, pr_number=7))


class TestEmit(unittest.TestCase):
    def _run(self, tmp, payload_text, *extra):
        payload = _write(tmp / "review-payload.json", payload_text)
        pr = _write(tmp / "pr.json", json.dumps(PR_JSON))
        out = tmp / "out" / "findings.json"
        stderr = io.StringIO()
        with unittest.mock.patch("sys.stderr", stderr):
            rc = reviewbench.main(
                [
                    "emit",
                    "--payload", str(payload),
                    "--pr-json", str(pr),
                    "--out", str(out),
                    "--agent", "bot",
                    "--head", HEAD,
                    "--pr-number", "7",
                    *extra,
                ]
            )
        return rc, out, stderr.getvalue()

    def test_writes_a_valid_findings_file(self):
        payload = {"sections": [{"findings": [{"path": "a.py", "line": 2, "title": "t", "body": "b"}]}]}
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, err = self._run(Path(tmp), json.dumps(payload), "--base", BASE)
            doc = json.loads(out.read_text())
        self.assertEqual(rc, 0)
        self.assertEqual(doc["pr"], {"repo": PR_JSON["repo"], "pr_number": 7, "base": BASE, "head": HEAD})
        self.assertEqual(doc["agent"], "bot")
        self.assertEqual(doc["findings"][0]["file"], "a.py")
        self.assertIn("1 finding", err)

    def test_base_defaults_to_pr_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, _ = self._run(Path(tmp), json.dumps({"sections": []}))
            doc = json.loads(out.read_text())
        self.assertEqual(rc, 0)
        self.assertEqual(doc["pr"]["base"], BASE)
        self.assertEqual(doc["findings"], [])

    def test_missing_or_malformed_payload_still_writes_an_empty_review(self):
        for text in ("", "{not json", "[1, 2]"):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                rc, out, err = self._run(Path(tmp), text)
                doc = json.loads(out.read_text())
                self.assertEqual(rc, 0)
                self.assertEqual(doc["findings"], [])
                self.assertIn("payload", err)

    def test_respects_the_limit(self):
        findings = [{"path": "a.py", "line": n, "title": f"t{n}"} for n in range(1, 10)]
        with tempfile.TemporaryDirectory() as tmp:
            _, out, _ = self._run(Path(tmp), json.dumps({"findings": findings}), "--max", "4")
            self.assertEqual(len(json.loads(out.read_text())["findings"]), 4)

    def test_refuses_to_write_an_invalid_document(self):
        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.object(reviewbench, "validate", return_value=["boom"]):
                rc, out, err = self._run(Path(tmp), json.dumps({"sections": []}))
            self.assertEqual(rc, 1)
            self.assertFalse(out.exists())
            self.assertIn("boom", err)

    def _session(self, tmp):
        session = tmp / "session"
        (session / "final").mkdir(parents=True)
        _write(session / "logic.json", '{"findings": []}')
        _write(session / "review-payload.json", '{"sections": []}')
        _write(session / "run.log", "not copied")
        _write(session / "final" / "panel.json", "nested, not copied")
        return session

    def test_passes_dir_copies_top_level_pass_outputs_beside_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            rc, out, _ = self._run(tmp, json.dumps({"sections": []}), "--passes-dir", str(self._session(tmp)))
            copied = sorted(p.name for p in (out.parent / "passes").iterdir())
            self.assertEqual(rc, 0)
            self.assertEqual(copied, ["logic.json", "review-payload.json"])

    def test_passes_are_copied_even_when_emit_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            with unittest.mock.patch.object(reviewbench, "validate", return_value=["boom"]):
                rc, out, _ = self._run(tmp, "{}", "--passes-dir", str(self._session(tmp)))
            self.assertEqual(rc, 1)
            self.assertTrue((out.parent / "passes" / "logic.json").is_file())

    def test_a_failed_copy_warns_and_still_emits(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            session = self._session(tmp)
            with unittest.mock.patch.object(reviewbench.shutil, "copyfile", side_effect=OSError("disk full")):
                rc, out, err = self._run(tmp, "{}", "--passes-dir", str(session))
            self.assertEqual(rc, 0)
            self.assertTrue(out.is_file())
            self.assertIn("disk full", err)

    def test_copy_passes_reports_the_count_and_tolerates_a_missing_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.assertEqual(reviewbench.copy_passes(self._session(tmp), tmp / "o" / "findings.json"), 2)
            self.assertEqual(reviewbench.copy_passes(tmp / "absent", tmp / "p" / "findings.json"), 0)


class TestValidateCommand(unittest.TestCase):
    def _run(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "findings.json", text)
            stderr = io.StringIO()
            with unittest.mock.patch("sys.stderr", stderr):
                rc = reviewbench.main(
                    ["validate", "--file", str(path), "--head", HEAD, "--pr-number", "7"]
                )
        return rc, stderr.getvalue()

    def test_accepts_a_valid_file(self):
        doc = {"pr": {"repo": "r", "pr_number": 7, "base": BASE, "head": HEAD}, "agent": "bot", "findings": []}
        rc, err = self._run(json.dumps(doc))
        self.assertEqual(rc, 0)
        self.assertIn("valid", err)

    def test_rejects_malformed_json_and_bad_content(self):
        self.assertEqual(self._run("{")[0], 1)
        rc, err = self._run(json.dumps({"pr": {}, "agent": "bot", "findings": []}))
        self.assertEqual(rc, 1)
        self.assertIn("head", err)


if __name__ == "__main__":
    unittest.main()
