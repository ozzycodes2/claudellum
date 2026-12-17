"""Tests for review/scripts/findings_ledger.py normalization.

Four review passes emit four incompatible finding shapes; these cover the
differences that break a naive reader -- the location key, the remedy key, a
severity one producer emits and another does not -- plus the cases where a
finding legitimately carries no location at all. Run with:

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

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "findings_ledger.py"
_spec = importlib.util.spec_from_file_location("findings_ledger", _SCRIPT)
findings_ledger = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(findings_ledger)

normalize = findings_ledger.normalize
build_ledger = findings_ledger.build_ledger
append_findings = findings_ledger.append_findings
parse_pr_url = findings_ledger.parse_pr_url
repo_slug = findings_ledger.repo_slug
match_refactoring = findings_ledger.match_refactoring

PR_URL = "https://github.com/acme/widgets/pull/42"


def _only(findings):
    assert len(findings) == 1, f"expected exactly one finding, got {len(findings)}"
    return findings[0]


class PrUrlTest(unittest.TestCase):
    def test_parses_owner_repo_number(self):
        got = parse_pr_url(PR_URL)
        self.assertEqual(got["owner"], "acme")
        self.assertEqual(got["name"], "widgets")
        self.assertEqual(got["number"], 42)

    def test_parses_enterprise_host(self):
        got = parse_pr_url("https://github.acme-corp.net/team/svc/pull/7")
        self.assertEqual(got["name_with_owner"], "team/svc")
        self.assertEqual(got["number"], 7)

    def test_rejects_non_pr_url(self):
        with self.assertRaises(ValueError):
            parse_pr_url("https://github.com/acme/widgets/issues/42")

    def test_slug_cannot_collide_across_owner_boundary(self):
        """`a/b-c` and `a-b/c` must not land on the same directory."""
        self.assertNotEqual(repo_slug("a", "b-c"), repo_slug("a-b", "c"))


class PathCommandTest(unittest.TestCase):
    """`path` exists so callers need no shell slug logic."""

    def test_path_from_pr_url(self):
        p = findings_ledger.ledger_path("acme", "widgets", 42, home="/h")
        self.assertEqual(
            str(p), "/h/.claude/review-findings/acme__widgets/pr-42.json"
        )

    def test_underscore_in_repo_name_survives(self):
        p = findings_ledger.ledger_path("acme", "my_repo", 7, home="/h")
        self.assertIn("acme__my_repo", str(p))


class BugFinderShapeTest(unittest.TestCase):
    def test_suggestion_becomes_remedy_and_refactoring_is_matched(self):
        f = _only(normalize("bug-finder", {"findings": [{
            "severity": "high", "path": "src/a.rs", "line": 12,
            "title": "Handler reaches into Config internals",
            "body": "Reads three private fields.",
            "suggestion": "Move Function onto Config.",
        }]}))
        self.assertEqual(f["remedy"], "Move Function onto Config.")
        self.assertEqual(f["refactoring"], "Move Function")
        self.assertEqual(f["kind"], "code-smell")
        self.assertTrue(f["blocking"])

    def test_finding_with_neither_path_nor_line_survives(self):
        """Architectural findings omit both by design and must not be dropped."""
        f = _only(normalize("domain-architecture", {"findings": [{
            "severity": "high",
            "title": "Dependency direction inverted",
            "body": "Core imports the HTTP adapter.",
            "suggestion": "Extract Interface in core; adapter implements it.",
        }]}))
        self.assertIsNone(f["path"])
        self.assertIsNone(f["line"])
        self.assertEqual(f["refactoring"], "Extract Interface")
        self.assertTrue(f["dedupe_key"])

    def test_explicit_decoration_overrides_severity_default(self):
        f = _only(normalize("change-evolution", {"findings": [{
            "severity": "critical", "label": "suggestion",
            "decoration": "non-blocking", "title": "Prefer a newtype",
        }]}))
        self.assertEqual(f["severity"], "critical")
        self.assertFalse(f["blocking"])

    def test_question_label_routes_to_design_decision(self):
        f = _only(normalize("data-contracts", {"findings": [{
            "severity": "medium", "label": "question",
            "title": "Is the dual write intentional?",
        }]}))
        self.assertEqual(f["kind"], "design-decision")

    def test_praise_is_dropped(self):
        """Praise has no remedy, so it must never reach the fix worklist."""
        self.assertEqual(normalize("bug-finder", {"findings": [{
            "severity": "low", "label": "praise",
            "title": "Clean separation of the parser and the writer",
        }]}), [])

    def test_praise_is_dropped_from_every_label_carrying_source(self):
        for source in ("domain-architecture", "data-contracts", "ops-reliability"):
            with self.subTest(source=source):
                self.assertEqual(normalize(source, {"findings": [{
                    "severity": "low", "label": "praise", "title": "Nice",
                }]}), [])

    def test_praise_drop_leaves_siblings_intact_and_ids_contiguous(self):
        ledger = build_ledger(pr_url=PR_URL, sources={"bug-finder": {"findings": [
            {"severity": "low", "label": "praise", "title": "Nice newtype"},
            {"severity": "high", "label": "issue", "title": "Unchecked index"},
        ]}})
        self.assertEqual([f["title"] for f in ledger["findings"]], ["Unchecked index"])
        self.assertEqual(ledger["action_order"], ["F001"])

    def test_medium_severity_does_not_block(self):
        f = _only(normalize("bug-finder", {"findings": [{
            "severity": "medium", "title": "Extract helper",
        }]}))
        self.assertFalse(f["blocking"])

    def test_unknown_severity_falls_back_to_medium(self):
        f = _only(normalize("bug-finder", {"findings": [{
            "severity": "catastrophic", "title": "Whatever",
        }]}))
        self.assertEqual(f["severity"], "medium")
        self.assertFalse(f["blocking"])

    def test_empty_findings_list_is_valid(self):
        self.assertEqual(normalize("bug-finder", {"findings": []}), [])


class DocsDriftShapeTest(unittest.TestCase):
    """docs-drift puts the remedy in `fix`, not `suggestion`."""

    def test_fix_key_becomes_remedy(self):
        f = _only(normalize("docs-drift", {"findings": [{
            "severity": "high", "facet": "drift", "drift_class": "superseded-model",
            "path": "docs/api.md", "line": 42, "title": "Doc names a retired model",
            "body": "README still cites the old default.",
            "doc_says": "defaults to v1", "code_says": "defaults to v2",
            "fix": "Update the sentence to v2.",
        }]}))
        self.assertEqual(f["remedy"], "Update the sentence to v2.")
        self.assertEqual(f["kind"], "docs-prose")
        self.assertEqual(f["extra"]["doc_says"], "defaults to v1")
        self.assertEqual(f["extra"]["code_says"], "defaults to v2")
        self.assertIn("doc says: defaults to v1", f["body"])

    def test_low_severity_is_preserved_not_coerced(self):
        """docs-drift emits `low`; the bug-finder does not. Keep it."""
        f = _only(normalize("docs-drift", {"findings": [{
            "severity": "low", "path": "README.md", "title": "Wordy intro",
            "fix": "Tighten it.",
        }]}))
        self.assertEqual(f["severity"], "low")
        self.assertFalse(f["blocking"])

    def test_rendered_lag_is_a_generated_artifact(self):
        """A regenerated artifact must never be routed to a prose rewrite."""
        f = _only(normalize("docs-drift", {"findings": [{
            "severity": "medium", "drift_class": "rendered-lag",
            "path": "docs/cli.md", "title": "Rendered CLI help is stale",
            "fix": "regenerate docs/cli.md",
        }]}))
        self.assertEqual(f["kind"], "generated-artifact")
        self.assertEqual(f["extra"]["drift_class"], "rendered-lag")

    def test_stale_comment_routes_to_code_comment(self):
        f = _only(normalize("docs-drift", {"findings": [{
            "severity": "medium", "drift_class": "stale-comment",
            "path": "src/a.rs", "line": 9, "title": "Comment contradicts the code",
            "fix": "Correct it from the implementation.",
        }]}))
        self.assertEqual(f["kind"], "code-comment")


class SecurityScanShapeTest(unittest.TestCase):
    """security-scan locates findings with `file`, and its bucket keys vary."""

    def test_file_key_becomes_path(self):
        f = _only(normalize("security-scan", {"critical_findings": [{
            "file": "src/db.py", "line": 88, "message": "SQL injection via f-string.",
            "fix": "Use a parameterized query.", "category": "injection", "cwe": "CWE-89",
        }]}))
        self.assertEqual(f["path"], "src/db.py")
        self.assertEqual(f["remedy"], "Use a parameterized query.")
        self.assertEqual(f["kind"], "security")
        self.assertEqual(f["extra"]["cwe"], "CWE-89")
        self.assertTrue(f["blocking"])

    def test_all_findings_buckets_are_globbed(self):
        """The skill's template and its builder disagree on which buckets exist."""
        got = normalize("security-scan", {
            "critical_findings": [{"file": "a.py", "message": "one"}],
            "high_findings": [{"file": "b.py", "message": "two"}],
            "medium_findings": [{"file": "c.py", "message": "three"}],
        })
        self.assertEqual(len(got), 3)
        self.assertEqual(
            {f["severity"] for f in got}, {"critical", "high", "medium"}
        )

    def test_bucket_name_supplies_severity_when_absent(self):
        f = _only(normalize("security-scan", {"high_findings": [
            {"file": "a.py", "message": "no severity key"}
        ]}))
        self.assertEqual(f["severity"], "high")

    def test_title_is_first_clause_of_message(self):
        f = _only(normalize("security-scan", {"critical_findings": [{
            "file": "a.py", "message": "Auth check missing. Any caller can read it.",
        }]}))
        self.assertEqual(f["title"], "Auth check missing")

    def test_code_excerpt_is_bounded(self):
        f = _only(normalize("security-scan", {"critical_findings": [{
            "file": "a.py", "message": "long line", "code": "x" * 5000,
        }]}))
        self.assertLessEqual(len(f["extra"]["code"]), 260)

    def test_secret_value_is_fingerprinted_never_stored(self):
        """The ledger is durable; a reported secret must not be written to it."""
        secret = "AKIAIOSFODNN7EXAMPLE"
        f = _only(normalize("security-scan", {"secrets_found": [{
            "file": "config.py", "line": 3, "type": "aws_access_key", "secret": secret,
        }]}))
        blob = json.dumps(f)
        self.assertNotIn(secret, blob)
        self.assertTrue(f["extra"]["secret_fingerprint"].startswith("sha256:"))
        self.assertEqual(f["severity"], "critical")

    def test_same_secret_fingerprints_identically(self):
        fp = findings_ledger.fingerprint
        self.assertEqual(fp("hunter2"), fp("hunter2"))
        self.assertNotEqual(fp("hunter2"), fp("hunter3"))

    def test_dependency_vulnerability_routes_to_dependency(self):
        f = _only(normalize("security-scan", {"dependency_vulnerabilities": [{
            "package": "urllib3", "severity": "high", "cve": "CVE-2024-0001",
            "installed_version": "1.0", "fixed_version": "1.2",
        }]}))
        self.assertEqual(f["kind"], "dependency")
        self.assertIn("urllib3", f["title"])
        self.assertEqual(f["extra"]["cve"], "CVE-2024-0001")


class CiShapeTest(unittest.TestCase):
    def test_transient_infra_failure_is_not_a_finding(self):
        """`info` means re-run the check -- there is no code change to make."""
        self.assertEqual(normalize("ci", {
            "auto_fixable": False, "fix_type": None, "severity": "info",
            "summary": "Infrastructure failure (timeout/network)",
            "suggestion": "Re-run the CI check — likely transient",
        }), [])

    def test_ci_finding_with_only_a_check_name_has_no_path(self):
        f = _only(normalize("ci", {
            "auto_fixable": True, "fix_type": "lint", "severity": "medium",
            "summary": "Plugin lint check failed", "suggestion": "Run the linter",
            "check_name": "lint (rust)",
        }))
        self.assertIsNone(f["path"])
        self.assertIsNone(f["line"])
        self.assertEqual(f["kind"], "lint")
        self.assertEqual(f["external_ref"]["kind"], "ci_check")
        self.assertEqual(f["external_ref"]["check_name"], "lint (rust)")

    def test_sync_derived_routes_to_generated_artifact(self):
        f = _only(normalize("ci", {
            "auto_fixable": True, "fix_type": "sync_derived", "severity": "medium",
            "summary": "Derived files out of sync", "suggestion": "Run the sync script",
        }))
        self.assertEqual(f["kind"], "generated-artifact")

    def test_security_check_failure_routes_to_security(self):
        f = _only(normalize("ci", {
            "auto_fixable": False, "fix_type": None, "severity": "high",
            "summary": "Security check failure",
            "suggestion": "Review security findings — never auto-fix",
        }))
        self.assertEqual(f["kind"], "security")


class ReviewThreadShapeTest(unittest.TestCase):
    def test_thread_id_is_preserved_as_the_return_path(self):
        f = _only(normalize("review-thread", {"threads": [{
            "thread_id": "PRRT_kwDO", "comment_id": 9911, "author": "octocat",
            "path": "src/a.rs", "line": 5, "severity": "high",
            "body": "This swallows the error.\nPlease propagate it.",
        }]}))
        self.assertEqual(f["external_ref"]["thread_id"], "PRRT_kwDO")
        self.assertEqual(f["external_ref"]["author"], "octocat")
        self.assertEqual(f["title"], "This swallows the error.")
        self.assertTrue(f["blocking"])

    def test_bare_thread_object_is_accepted(self):
        f = _only(normalize("review-thread", {
            "thread_id": "T1", "path": "a.py", "body": "nit: rename this",
        }))
        self.assertEqual(f["external_ref"]["thread_id"], "T1")


class RefactoringMatchTest(unittest.TestCase):
    def test_longest_name_wins(self):
        """`Extract Class` must not be shadowed by `Extract Function`."""
        self.assertEqual(match_refactoring("apply Extract Class here"), "Extract Class")

    def test_guard_clause_name_matches_in_full(self):
        got = match_refactoring("Replace Nested Conditional with Guard Clauses")
        self.assertEqual(got, "Replace Nested Conditional with Guard Clauses")

    def test_kerievsky_names_are_matched(self):
        self.assertEqual(
            match_refactoring("use Unify Interfaces with Adapter"),
            "Unify Interfaces with Adapter",
        )

    def test_matching_is_case_insensitive(self):
        self.assertEqual(match_refactoring("move function onto Config"), "Move Function")

    def test_no_match_returns_none(self):
        self.assertIsNone(match_refactoring("just tidy it up a bit"))


class BuildLedgerTest(unittest.TestCase):
    def setUp(self):
        self.sources = {
            "bug-finder": {"findings": [
                {"severity": "critical", "path": "src/a.rs", "line": 1,
                 "title": "Null deref", "suggestion": "Guard it."}
            ]},
            "docs-drift": {"findings": [
                {"severity": "low", "path": "README.md", "title": "Wordy",
                 "fix": "Tighten.", "facet": "drift", "drift_class": "duplicated-claim"}
            ]},
            "security-scan": {"critical_findings": [
                {"file": "src/db.py", "line": 8, "message": "SQLi", "fix": "Parameterize."}
            ]},
        }
        self.analysis = {
            "languages": {"primary": "rust"},
            "test_setup": {"test_command": "just test", "can_run_safely": True,
                           "safety_notes": ""},
            "build_system": {"commands": {"lint": "just lint", "test": "just test"}},
            "risk_class": ["domain"],
            "head_sha": "abc123",
            "head_branch": "feat/x",
        }

    def test_every_source_contributes_and_ids_are_unique(self):
        led = build_ledger(pr_url=PR_URL, sources=self.sources, analysis=self.analysis)
        self.assertEqual(len(led["findings"]), 3)
        ids = [f["id"] for f in led["findings"]]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(led["action_order"], ids)

    def test_context_is_copied_in_not_referenced(self):
        """The analysis JSON lives in a /tmp dir that is gone when `fix` runs."""
        led = build_ledger(pr_url=PR_URL, sources=self.sources, analysis=self.analysis)
        self.assertEqual(led["context"]["test_setup"]["test_command"], "just test")
        self.assertTrue(led["context"]["test_setup"]["can_run_safely"])
        self.assertEqual(led["context"]["build_system"]["commands"]["lint"], "just lint")
        self.assertEqual(led["context"]["languages"]["primary"], "rust")

    def test_raw_sources_round_trip_losslessly(self):
        led = build_ledger(pr_url=PR_URL, sources=self.sources, analysis=self.analysis)
        self.assertEqual(led["raw_sources"], self.sources)
        reloaded = json.loads(json.dumps(led))
        self.assertEqual(reloaded["raw_sources"], self.sources)

    def test_no_secret_survives_anywhere_in_the_ledger(self):
        """Fingerprinting the finding is not enough -- raw_sources holds it too."""
        secret = "AKIAIOSFODNN7EXAMPLE"
        led = build_ledger(pr_url=PR_URL, analysis=self.analysis, sources={
            "security-scan": {"secrets_found": [
                {"file": "config.py", "line": 3, "type": "aws_access_key",
                 "secret": secret},
            ]},
        })
        self.assertNotIn(secret, json.dumps(led))
        raw = led["raw_sources"]["security-scan"]["secrets_found"][0]
        self.assertTrue(raw["secret"].startswith("sha256:"))
        # Non-credential fields are still preserved verbatim.
        self.assertEqual(raw["file"], "config.py")
        self.assertEqual(raw["type"], "aws_access_key")

    def test_appended_payloads_are_sanitized_too(self):
        secret = "ghp_000111222333444555666777888999aaabbb"
        led = build_ledger(pr_url=PR_URL, sources={})
        append_findings(led, "security-scan", {"secrets_found": [
            {"file": "ci.yml", "type": "github_pat", "secret": secret},
        ]})
        self.assertNotIn(secret, json.dumps(led))

    def test_raw_source_code_excerpts_are_bounded(self):
        led = build_ledger(pr_url=PR_URL, sources={
            "security-scan": {"critical_findings": [
                {"file": "a.py", "message": "m", "code": "y" * 9000},
            ]},
        })
        raw = led["raw_sources"]["security-scan"]["critical_findings"][0]
        self.assertLessEqual(len(raw["code"]), 260)

    def test_repo_and_pr_identity_come_from_the_url(self):
        led = build_ledger(pr_url=PR_URL, sources=self.sources, analysis=self.analysis)
        self.assertEqual(led["repo"]["name_with_owner"], "acme/widgets")
        self.assertEqual(led["pr"]["number"], 42)
        self.assertEqual(led["pr"]["head_sha"], "abc123")

    def test_ledger_starts_unlocked_with_no_runs(self):
        led = build_ledger(pr_url=PR_URL, sources=self.sources)
        self.assertIsNone(led["lock"])
        self.assertEqual(led["runs"], [])

    def test_build_with_no_sources_is_valid(self):
        led = build_ledger(pr_url=PR_URL, sources={})
        self.assertEqual(led["findings"], [])
        self.assertEqual(led["schema_version"], findings_ledger.SCHEMA_VERSION)


class AppendTest(unittest.TestCase):
    def setUp(self):
        self.led = build_ledger(pr_url=PR_URL, sources={"bug-finder": {"findings": [
            {"severity": "high", "path": "a.rs", "line": 1, "title": "One"}
        ]}})

    def test_appended_findings_continue_the_id_sequence(self):
        added = append_findings(self.led, "ci", {
            "auto_fixable": True, "fix_type": "lint", "severity": "medium",
            "summary": "lint failed", "check_name": "lint",
        })
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]["id"], "F002")
        self.assertEqual(len(self.led["findings"]), 2)
        self.assertIn("F002", self.led["action_order"])

    def test_duplicate_thread_is_not_appended_twice(self):
        """monitor-pr re-polls the same unresolved thread every tick."""
        thread = {"thread_id": "T1", "path": "a.rs", "line": 5, "body": "fix this"}
        first = append_findings(self.led, "review-thread", {"threads": [thread]})
        second = append_findings(self.led, "review-thread", {"threads": [thread]})
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertEqual(len(self.led["findings"]), 2)

    def test_transient_ci_failure_appends_nothing(self):
        added = append_findings(self.led, "ci", {
            "severity": "info", "summary": "timeout", "suggestion": "re-run"
        })
        self.assertEqual(added, [])
        self.assertEqual(len(self.led["findings"]), 1)


class AppendCreateTest(unittest.TestCase):
    """`monitor-pr` can run on a PR `/review:review` never looked at."""

    CI = json.dumps({
        "auto_fixable": True, "fix_type": "lint", "severity": "medium",
        "summary": "lint failed", "check_name": "lint",
    })

    def _run(self, argv, stdin):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with unittest.mock.patch("sys.stdin", io.StringIO(stdin)):
                rc = findings_ledger.main(argv)
        return rc, buf.getvalue()

    def test_append_refuses_a_missing_ledger_without_create(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "pr-42.json"
            with self.assertRaises(SystemExit) as cm:
                self._run(["append", "--ledger", str(target), "--source", "ci"], self.CI)
            self.assertIn("review:review", str(cm.exception))
            self.assertFalse(target.exists())

    def test_create_starts_a_ledger_with_no_context(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "pr-42.json"
            rc, out = self._run(
                ["append", "--ledger", str(target), "--source", "ci",
                 "--create", "--pr-url", PR_URL],
                self.CI,
            )
            self.assertEqual(rc, 0)
            self.assertIn("no test setup", out)
            led = findings_ledger.read_ledger(target)
            self.assertEqual(led["pr"]["number"], 42)
            self.assertEqual(led["repo"]["owner"], "acme")
            self.assertEqual(len(led["findings"]), 1)
            self.assertEqual(led["findings"][0]["id"], "F001")
            # The absence is the point: a consumer gets no local test command.
            self.assertEqual(led["context"], {})

    def test_create_without_pr_url_is_an_error(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "pr-42.json"
            with self.assertRaises(SystemExit) as cm:
                self._run(
                    ["append", "--ledger", str(target), "--source", "ci", "--create"],
                    self.CI,
                )
            self.assertIn("--pr-url", str(cm.exception))

    def test_create_is_ignored_when_the_ledger_already_exists(self):
        """The flag must not clobber a real review's context block."""
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "pr-42.json"
            findings_ledger.write_ledger(target, build_ledger(
                pr_url=PR_URL, sources={}, analysis={"languages": {"primary": "rust"}}))
            rc, out = self._run(
                ["append", "--ledger", str(target), "--source", "ci",
                 "--create", "--pr-url", PR_URL],
                self.CI,
            )
            self.assertEqual(rc, 0)
            self.assertNotIn("no test setup", out)
            led = findings_ledger.read_ledger(target)
            self.assertEqual(led["context"]["languages"]["primary"], "rust")


class AckTest(unittest.TestCase):
    """Acknowledgement is recorded so a re-run cannot reply to a reviewer twice."""

    def _ledger(self, td):
        led = build_ledger(pr_url=PR_URL, sources={"bug-finder": {"findings": [
            {"severity": "high", "path": "a.rs", "line": 1, "title": "One"}
        ]}})
        target = Path(td) / "pr-42.json"
        findings_ledger.write_ledger(target, led)
        return target

    def _ack(self, target, extra=()):
        argv = ["ack", "--ledger", str(target), "--id", "F001",
                "--thread", "PRRT_x", "--action", "reply+resolve", *extra]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = findings_ledger.main(argv)
        return rc, buf.getvalue()

    def test_ack_records_the_thread_and_action(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            rc, _ = self._ack(target, ["--url", "https://gh/c/1", "--run", "fix-1"])
            self.assertEqual(rc, 0)
            f = findings_ledger.read_ledger(target)["findings"][0]
            self.assertEqual(len(f["acknowledged"]), 1)
            a = f["acknowledged"][0]
            self.assertEqual(a["thread_id"], "PRRT_x")
            self.assertEqual(a["action"], "reply+resolve")
            self.assertEqual(a["url"], "https://gh/c/1")
            self.assertEqual(a["by"], "fix-1")

    def test_ack_does_not_change_status(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            before = findings_ledger.read_ledger(target)["findings"][0]["status"]
            self._ack(target)
            f = findings_ledger.read_ledger(target)["findings"][0]
            self.assertEqual(f["status"], before)
            self.assertIn("acknowledged", f["history"][-1]["note"])

    def test_a_second_ack_on_the_same_thread_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            self._ack(target)
            rc, out = self._ack(target)
            self.assertEqual(rc, 0)
            self.assertIn("already acknowledged", out)
            f = findings_ledger.read_ledger(target)["findings"][0]
            self.assertEqual(len(f["acknowledged"]), 1)

    def test_a_different_thread_appends_a_second_entry(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            self._ack(target)
            self._ack(target, [])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                findings_ledger.main(["ack", "--ledger", str(target), "--id", "F001",
                                      "--thread", "PRRT_y", "--action", "reply"])
            f = findings_ledger.read_ledger(target)["findings"][0]
            self.assertEqual([a["thread_id"] for a in f["acknowledged"]], ["PRRT_x", "PRRT_y"])

    def test_an_unknown_action_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    findings_ledger.main(["ack", "--ledger", str(target), "--id", "F001",
                                          "--thread", "T", "--action", "close"])

    def test_an_unknown_finding_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            with self.assertRaises(KeyError):
                findings_ledger.main(["ack", "--ledger", str(target), "--id", "F404",
                                      "--thread", "T", "--action", "reply"])


class FinalFindingsBuildTest(unittest.TestCase):
    """The pipeline's `final/<source>.json` files feed `build --source`."""

    PANEL = {"findings": [
        {"severity": "high", "path": "a.go", "line": 3, "title": "Long function",
         "suggestion": "Apply Extract Function to split it."},
        {"severity": "medium", "path": "b.go", "line": 9, "title": "Nil map write",
         "suggestion": "Initialize the map."},
    ]}
    DOCS = {"findings": [
        {"severity": "low", "path": "docs/a.md", "title": "Stale claim",
         "drift_class": "stale-claim", "code_says": "returns error",
         "fix": "Update the paragraph."},
    ]}

    def test_ledger_findings_equal_final_files(self):
        led = build_ledger(pr_url=PR_URL, sources={
            "panel": self.PANEL,
            "docs-drift": self.DOCS,
            "conventions": {"findings": []},
        })
        self.assertEqual(len(led["findings"]), 3)
        by_title = {f["title"]: f for f in led["findings"]}
        self.assertEqual(by_title["Long function"]["refactoring"], "Extract Function")
        docs = by_title["Stale claim"]
        self.assertEqual(docs["extra"]["drift_class"], "stale-claim")
        self.assertEqual(docs["remedy"], "Update the paragraph.")

    def test_empty_final_files_build_empty_ledger(self):
        led = build_ledger(pr_url=PR_URL, sources={
            "panel": {"findings": []},
            "docs-drift": {"findings": []},
            "conventions": {"findings": []},
        })
        self.assertEqual(led["findings"], [])

    def test_pr_fields_come_from_analysis(self):
        led = build_ledger(pr_url=PR_URL, sources={}, analysis={
            "head_sha": "abc123", "base_branch": "main", "head_branch": "feat-x"})
        self.assertEqual(led["pr"]["head_sha"], "abc123")
        self.assertEqual(led["pr"]["base_branch"], "main")
        self.assertEqual(led["pr"]["head_branch"], "feat-x")


class SetContextTest(unittest.TestCase):
    def _ledger(self, td, analysis=None):
        target = Path(td) / "pr-42.json"
        findings_ledger.write_ledger(
            target, build_ledger(pr_url=PR_URL, sources={}, analysis=analysis))
        return target

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = findings_ledger.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_merges_test_setup(self):
        setup = {"test_command": "make test", "can_run_safely": True}
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td, {"languages": {"primary": "go"}})
            rc, out, _ = self._run(
                ["set-context", "--ledger", str(target), "--json", json.dumps({"test_setup": setup})])
            self.assertEqual(rc, 0)
            self.assertEqual(out, "")
            ctx = findings_ledger.read_ledger(target)["context"]
            self.assertEqual(ctx["test_setup"], setup)
            self.assertEqual(ctx["languages"], {"primary": "go"})
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_creates_context_when_absent(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            led = findings_ledger.read_ledger(target)
            del led["context"]
            findings_ledger.write_ledger(target, led)
            rc, _, _ = self._run(
                ["set-context", "--ledger", str(target), "--json", '{"risk_class": ["ops"]}'])
            self.assertEqual(rc, 0)
            self.assertEqual(
                findings_ledger.read_ledger(target)["context"], {"risk_class": ["ops"]})

    def test_rejects_unknown_key(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            before = target.read_text()
            rc, _, err = self._run(
                ["set-context", "--ledger", str(target), "--json",
                 '{"test_setup": {"test_command": "x"}, "foo": 1}'])
            self.assertEqual(rc, 2)
            self.assertIn("foo", err)
            self.assertEqual(target.read_text(), before)

    def test_rejects_non_object_and_bad_json(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td)
            before = target.read_text()
            for bad in ('[1]', '"x"', '{not json'):
                rc, _, err = self._run(["set-context", "--ledger", str(target), "--json", bad])
                self.assertEqual(rc, 2)
                self.assertTrue(err)
            self.assertEqual(target.read_text(), before)


class RebuildCarriesContextTest(unittest.TestCase):
    """A re-review must not wipe the setup `set-context` recorded."""

    SETUP = {"test_command": "make test", "can_run_safely": True}

    def _build(self, td, analysis=None):
        argv = ["build", "--pr-url", PR_URL, "--out", str(Path(td) / "pr-42.json")]
        if analysis is not None:
            apath = Path(td) / "analysis.json"
            apath.write_text(json.dumps(analysis))
            argv += ["--analysis", str(apath)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(findings_ledger.main(argv), 0)
        return findings_ledger.read_ledger(Path(td) / "pr-42.json")

    def _record(self, td, ctx):
        with contextlib.redirect_stdout(io.StringIO()):
            findings_ledger.main(["set-context", "--ledger", str(Path(td) / "pr-42.json"),
                                  "--json", json.dumps(ctx)])

    def test_rebuild_keeps_recorded_test_setup_and_build_system(self):
        with tempfile.TemporaryDirectory() as td:
            self._build(td)
            self._record(td, {"test_setup": self.SETUP, "build_system": "make"})
            ctx = self._build(td)["context"]
            self.assertEqual(ctx["test_setup"], self.SETUP)
            self.assertEqual(ctx["build_system"], "make")

    def test_analysis_value_wins_over_the_previous_ledger(self):
        new = {"test_command": "go test ./...", "can_run_safely": True}
        with tempfile.TemporaryDirectory() as td:
            self._build(td)
            self._record(td, {"test_setup": self.SETUP, "build_system": "make"})
            ctx = self._build(td, {"test_setup": new})["context"]
            self.assertEqual(ctx["test_setup"], new)
            self.assertEqual(ctx["build_system"], "make")

    def test_other_context_keys_are_not_carried_over(self):
        with tempfile.TemporaryDirectory() as td:
            self._build(td, {"languages": {"primary": "go"}})
            self.assertNotIn("languages", self._build(td)["context"])

    def test_unreadable_previous_ledger_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pr-42.json").write_text("{not json")
            self.assertEqual(self._build(td)["context"], {})


class LedgerIoTest(unittest.TestCase):
    def test_write_is_atomic_and_owner_only(self):
        led = build_ledger(pr_url=PR_URL, sources={})
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "acme__widgets" / "pr-42.json"
            findings_ledger.write_ledger(target, led)
            self.assertTrue(target.exists())
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(findings_ledger.read_ledger(target)["pr"]["number"], 42)

    def test_round_trip_preserves_the_document(self):
        led = build_ledger(pr_url=PR_URL, sources={"bug-finder": {"findings": [
            {"severity": "high", "path": "a.rs", "line": 2, "title": "T",
             "suggestion": "Extract Function"}
        ]}})
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "pr-42.json"
            findings_ledger.write_ledger(target, led)
            self.assertEqual(findings_ledger.read_ledger(target), led)


class StatusTransitionTest(unittest.TestCase):
    def setUp(self):
        self.led = build_ledger(pr_url=PR_URL, sources={"bug-finder": {"findings": [
            {"severity": "high", "path": "a.rs", "line": 1, "title": "One"}
        ]}})
        self.f = self.led["findings"][0]

    def test_new_findings_start_open_with_history(self):
        self.assertEqual(self.f["status"], "open")
        self.assertEqual(self.f["history"][0]["to"], "open")

    def test_transition_appends_history(self):
        findings_ledger._transition(self.f, "claimed", "run-1")
        self.assertEqual(self.f["status"], "claimed")
        self.assertEqual(self.f["history"][-1]["from"], "open")
        self.assertEqual(self.f["history"][-1]["to"], "claimed")


class FinalDirTest(unittest.TestCase):
    """`build --final-dir` stands in for the shell loop over final/*.json."""

    FINDING = {"severity": "high", "path": "a.py", "line": 3, "title": "T", "body": "b"}

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = findings_ledger.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def _final(self, td, names):
        final = Path(td) / "final"
        final.mkdir()
        for name in names:
            (final / f"{name}.json").write_text(json.dumps({"findings": [dict(self.FINDING, title=name)]}))
        return final

    def test_adds_one_source_per_file_named_for_it(self):
        with tempfile.TemporaryDirectory() as td:
            final = self._final(td, ["panel", "docs-drift", "conventions"])
            (final / "notes.txt").write_text("ignored")
            out = Path(td) / "pr-42.json"
            rc, stdout, _ = self._run(["build", "--pr-url", PR_URL, "--out", str(out), "--final-dir", str(final)])
            self.assertEqual(rc, 0)
            self.assertIn("3 findings", stdout)
            ledger = findings_ledger.read_ledger(out)
            self.assertEqual(sorted(ledger["raw_sources"]), ["conventions", "docs-drift", "panel"])

    def test_an_explicit_source_wins_over_the_same_name(self):
        with tempfile.TemporaryDirectory() as td:
            final = self._final(td, ["panel"])
            other = Path(td) / "other.json"
            other.write_text(json.dumps({"findings": []}))
            out = Path(td) / "pr-42.json"
            rc, stdout, _ = self._run(["build", "--pr-url", PR_URL, "--out", str(out),
                                       "--final-dir", str(final), "--source", f"panel={other}"])
            self.assertEqual(rc, 0)
            self.assertIn("0 findings", stdout)

    def test_an_empty_or_missing_dir_builds_nothing_and_warns(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "pr-42.json"
            for final in (self._final(td, []), Path(td) / "absent"):
                rc, _, err = self._run(["build", "--pr-url", PR_URL, "--out", str(out), "--final-dir", str(final)])
                self.assertEqual(rc, 1)
                self.assertIn("ledger not built", err)
            self.assertFalse(out.exists())



def _cli(argv, stdin=""):
    """Run findings_ledger.main, returning (rc, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        with unittest.mock.patch("sys.stdin", io.StringIO(stdin)):
            rc = findings_ledger.main(argv)
    return rc, out.getvalue(), err.getvalue()


def _kv(text):
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


# A poll-pr.sh --out snapshot: one classified failing check, one unclassified,
# one bot thread and one human thread.
SNAPSHOT = {
    "pr": 42, "repo": "acme/widgets",
    "checks": {
        "failing": [
            {"name": "lint", "link": "https://github.com/acme/widgets/actions/runs/1/job/2",
             "classification": {"auto_fixable": True, "fix_type": "lint", "severity": "medium",
                                "summary": "Plugin lint check failed", "suggestion": "run lint",
                                "details": {}}},
            {"name": "deploy-preview", "link": "https://ci.example/7"},
        ],
        "pending": [], "passing": 3,
    },
    "threads": {
        "bot": [{"id": "PRRT_bot", "isResolved": False, "isOutdated": False,
                 "author": "claude[bot]", "path": "a.rs", "line": 5, "body": "Swallowed error"}],
        "human": [{"id": "PRRT_human", "isResolved": False, "isOutdated": False,
                   "author": "dana", "path": "b.rs", "line": 9, "body": "Rename this?"}],
    },
}


class SnapshotAppendTest(unittest.TestCase):
    """monitor-pr names what to append; the JSON comes from the poll snapshot."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.snap = Path(self.td.name) / "poll.json"
        self.snap.write_text(json.dumps(SNAPSHOT))
        self.ledger = Path(self.td.name) / "pr-42.json"

    def _append(self, *extra):
        return _cli(["append", "--ledger", str(self.ledger), "--from", str(self.snap),
                     "--create", "--pr-url", PR_URL, *extra])

    def test_a_classified_check_appends_its_classification(self):
        rc, out, _ = self._append("--source", "ci", "--check", "lint")
        self.assertEqual(rc, 0)
        self.assertIn("F001", out)
        f = _only(findings_ledger.read_ledger(self.ledger)["findings"])
        self.assertEqual(f["kind"], "lint")
        self.assertEqual(f["title"], "Plugin lint check failed")
        self.assertEqual(f["external_ref"]["check_name"], "lint")
        self.assertEqual(f["external_ref"]["run_url"], SNAPSHOT["checks"]["failing"][0]["link"])

    def test_an_unclassified_check_still_names_the_check(self):
        rc, _, _ = self._append("--source", "ci", "--check", "deploy-preview")
        self.assertEqual(rc, 0)
        f = _only(findings_ledger.read_ledger(self.ledger)["findings"])
        self.assertIn("deploy-preview", f["title"])
        self.assertEqual(f["external_ref"]["run_url"], "https://ci.example/7")

    def test_two_checks_append_two_findings(self):
        rc, out, _ = self._append("--source", "ci", "--check", "lint", "--check", "deploy-preview")
        self.assertEqual(rc, 0)
        self.assertIn("F001, F002", out)

    def test_only_the_named_threads_are_appended(self):
        """A gated human thread stays out of the ledger by not being named."""
        rc, _, _ = self._append("--source", "review-thread", "--thread", "PRRT_bot")
        self.assertEqual(rc, 0)
        f = _only(findings_ledger.read_ledger(self.ledger)["findings"])
        self.assertEqual(f["external_ref"]["thread_id"], "PRRT_bot")
        self.assertEqual(f["path"], "a.rs")

    def test_a_human_thread_can_be_appended_once_approved(self):
        rc, _, _ = self._append("--source", "review-thread", "--thread", "PRRT_human")
        self.assertEqual(rc, 0)
        f = _only(findings_ledger.read_ledger(self.ledger)["findings"])
        self.assertEqual(f["external_ref"]["author"], "dana")

    def test_unknown_names_are_errors_and_write_nothing(self):
        for extra in (("--source", "ci", "--check", "nope"),
                      ("--source", "review-thread", "--thread", "PRRT_nope")):
            with self.assertRaises(SystemExit) as cm:
                self._append(*extra)
            self.assertIn("poll snapshot", str(cm.exception))
            self.assertFalse(self.ledger.exists())

    def test_selectors_must_match_the_source(self):
        for extra, word in ((("--source", "review-thread", "--check", "lint"), "--source ci"),
                            (("--source", "ci", "--thread", "PRRT_bot"), "review-thread")):
            with self.assertRaises(SystemExit) as cm:
                self._append(*extra)
            self.assertIn(word, str(cm.exception))

    def test_a_snapshot_with_missing_sections_finds_nothing(self):
        with self.assertRaises(SystemExit):
            findings_ledger.snapshot_payloads({}, "ci", ["lint"])
        with self.assertRaises(SystemExit):
            findings_ledger.snapshot_payloads({"threads": None}, "review-thread", (), ["x"])


class SetContextFileTest(unittest.TestCase):
    def test_reads_the_json_from_a_file(self):
        setup = {"test_command": "pytest -k 'not slow'", "can_run_safely": True}
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "pr-42.json"
            findings_ledger.write_ledger(target, build_ledger(pr_url=PR_URL, sources={}))
            src = Path(td) / "ctx.json"
            src.write_text(json.dumps({"test_setup": setup}))
            rc, _, _ = _cli(["set-context", "--ledger", str(target), "--json-file", str(src)])
            self.assertEqual(rc, 0)
            self.assertEqual(findings_ledger.read_ledger(target)["context"]["test_setup"], setup)

    def test_a_missing_or_bad_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "pr-42.json"
            findings_ledger.write_ledger(target, build_ledger(pr_url=PR_URL, sources={}))
            before = target.read_text()
            rc, _, err = _cli(["set-context", "--ledger", str(target),
                               "--json-file", str(Path(td) / "absent.json")])
            self.assertEqual(rc, 2)
            self.assertIn("cannot read", err)
            bad = Path(td) / "bad.json"
            bad.write_text("{nope")
            rc, _, err = _cli(["set-context", "--ledger", str(target), "--json-file", str(bad)])
            self.assertEqual(rc, 2)
            self.assertIn("--json-file is not valid JSON", err)
            self.assertEqual(target.read_text(), before)

    def test_json_and_json_file_are_exclusive(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                findings_ledger.main(["set-context", "--ledger", "x", "--json", "{}",
                                      "--json-file", "y"])


_FAKE_GH = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
printf '%s' "$FAKE_GH_OUT"
printf '%s' "$FAKE_GH_ERR" >&2
exit "${FAKE_GH_RC:-0}"
"""


class InitTest(unittest.TestCase):
    """init replaces the `$(gh …)` prologue of fix Step 0 and monitor-pr."""

    VIEW = {"number": 42, "url": PR_URL, "headRefName": "feat-x", "isCrossRepository": False}

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        root = Path(self.td.name)
        self.gh = root / "gh"
        self.gh.write_text(_FAKE_GH)
        self.gh.chmod(0o755)
        self.log = root / "gh.log"
        self.home = root / "home"
        self.scratch = root / "tmp"
        self.scratch.mkdir()

    def _init(self, *extra, view=None, rc=0, err=""):
        env = {"FAKE_GH_LOG": str(self.log), "FAKE_GH_OUT": json.dumps(view or self.VIEW),
               "FAKE_GH_RC": str(rc), "FAKE_GH_ERR": err}
        with unittest.mock.patch.dict("os.environ", env):
            return _cli(["init", "--gh", str(self.gh), "--home", str(self.home),
                         "--scratch-root", str(self.scratch), *extra])

    def test_prints_everything_later_steps_quote(self):
        rc, out, _ = self._init("--for", "fix", "--pr", "42")
        self.assertEqual(rc, 0)
        kv = _kv(out)
        self.assertEqual(kv["pr_number"], "42")
        self.assertEqual(kv["pr_url"], PR_URL)
        self.assertEqual(kv["repo"], "acme/widgets")
        self.assertEqual(kv["owner"], "acme")
        self.assertEqual(kv["name"], "widgets")
        self.assertEqual(kv["head_branch"], "feat-x")
        self.assertEqual(kv["cross_repo"], "false")
        self.assertEqual(
            kv["ledger"],
            str(self.home / ".claude" / "review-findings" / "acme__widgets" / "pr-42.json"))
        self.assertEqual(kv["ledger_exists"], "false")
        self.assertRegex(kv["run_id"], r"^fix-\d{8}T\d{6}Z-\d+$")
        scratch = Path(kv["scratch_dir"])
        self.assertEqual(scratch, self.scratch / "review-acme__widgets-pr-42")
        self.assertTrue(scratch.is_dir())
        self.assertEqual(scratch.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.log.read_text().split(),
                         ["pr", "view", "42", "--json", "number,url,headRefName,isCrossRepository"])

    def test_monitor_run_id_and_repo_flag(self):
        rc, out, _ = self._init("--for", "monitor", "--pr", "42", "--repo", "acme/widgets")
        self.assertEqual(rc, 0)
        self.assertRegex(_kv(out)["run_id"], r"^monitor-42-\d{8}T\d{6}Z$")
        self.assertIn("--repo acme/widgets", self.log.read_text())

    def test_no_pr_asks_for_the_current_branch(self):
        rc, _, _ = self._init("--for", "fix")
        self.assertEqual(rc, 0)
        self.assertTrue(self.log.read_text().startswith("pr view --json"))

    def test_reports_an_existing_ledger_and_a_fork(self):
        ledger = findings_ledger.ledger_path("acme", "widgets", 42, str(self.home))
        findings_ledger.write_ledger(ledger, build_ledger(pr_url=PR_URL, sources={}))
        rc, out, _ = self._init("--for", "fix", view={**self.VIEW, "isCrossRepository": True})
        self.assertEqual(rc, 0)
        self.assertEqual(_kv(out)["ledger_exists"], "true")
        self.assertEqual(_kv(out)["cross_repo"], "true")

    def test_reuses_its_own_scratch_dir(self):
        self._init("--for", "monitor")
        rc, _, _ = self._init("--for", "monitor")
        self.assertEqual(rc, 0)

    def test_gh_failure_is_an_error_line(self):
        rc, out, err = self._init("--for", "fix", rc=1, err="no pull requests found")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("error: gh pr view: no pull requests found", err)
        rc, _, err = self._init("--for", "fix", rc=4)
        self.assertIn("exit 4", err)

    def test_unreadable_or_non_pr_output_is_an_error(self):
        env = {"FAKE_GH_LOG": str(self.log), "FAKE_GH_OUT": "not json"}
        with unittest.mock.patch.dict("os.environ", env):
            rc, _, err = _cli(["init", "--for", "fix", "--gh", str(self.gh),
                               "--scratch-root", str(self.scratch)])
        self.assertEqual(rc, 1)
        self.assertIn("unreadable", err)
        rc, _, err = self._init("--for", "fix", view={"url": "https://x/y"})
        self.assertEqual(rc, 1)
        self.assertIn("not a PR URL", err)

    def test_a_missing_gh_is_an_error(self):
        rc, _, err = _cli(["init", "--for", "fix", "--gh", str(Path(self.td.name) / "absent")])
        self.assertEqual(rc, 1)
        self.assertIn("error: gh pr view", err)

    def test_a_planted_scratch_path_is_refused(self):
        target = Path(self.td.name) / "elsewhere"
        target.mkdir()
        (self.scratch / "review-acme__widgets-pr-42").symlink_to(target)
        rc, _, err = self._init("--for", "fix")
        self.assertEqual(rc, 1)
        self.assertIn("not a directory", err)

    def test_another_users_scratch_dir_is_refused(self):
        with unittest.mock.patch("os.getuid", return_value=os.getuid() + 1):
            rc, _, err = self._init("--for", "fix")
        self.assertEqual(rc, 1)
        self.assertIn("not you", err)

    def test_default_gh_honors_review_gh(self):
        with unittest.mock.patch.dict("os.environ", {"REVIEW_GH": "/opt/gh"}):
            self.assertEqual(findings_ledger._default_gh(), "/opt/gh")
        with unittest.mock.patch.dict("os.environ", {"REVIEW_GH": ""}):
            self.assertEqual(findings_ledger._default_gh(), "gh")

    def test_make_run_id_formats(self):
        now = findings_ledger._dt.datetime(2026, 1, 2, 3, 4, 5)
        self.assertEqual(findings_ledger.make_run_id("fix", 7, now, 99), "fix-20260102T030405Z-99")
        self.assertEqual(findings_ledger.make_run_id("monitor", 7, now), "monitor-7-20260102T030405Z")


class RunTest(unittest.TestCase):
    """run executes the recorded command, which may be compound, and gates on safety."""

    def _ledger(self, td, context):
        target = Path(td) / "pr-42.json"
        led = build_ledger(pr_url=PR_URL, sources={})
        led["context"] = context
        findings_ledger.write_ledger(target, led)
        return target

    def test_runs_the_test_command_and_returns_its_status(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = {"test_setup": {"test_command": "touch ran && exit 4", "can_run_safely": True}}
            target = self._ledger(td, ctx)
            rc, _, err = _cli(["run", "--ledger", str(target), "--name", "test", "--cwd", td])
            self.assertEqual(rc, 4)
            self.assertTrue((Path(td) / "ran").exists())
            self.assertIn("run: touch ran && exit 4", err)

    def test_refuses_a_suite_that_is_not_safe_to_run(self):
        with tempfile.TemporaryDirectory() as td:
            for setup in ({"test_command": "touch ran", "can_run_safely": False},
                          {"test_command": "touch ran"}):
                target = self._ledger(td, {"test_setup": setup})
                rc, _, err = _cli(["run", "--ledger", str(target), "--name", "test", "--cwd", td])
                self.assertEqual(rc, 3)
                self.assertIn("can_run_safely", err)
            self.assertFalse((Path(td) / "ran").exists())

    def test_runs_a_build_system_command(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td, {"build_system": {"commands": {"lint": "true"}}})
            rc, _, _ = _cli(["run", "--ledger", str(target), "--name", "lint", "--cwd", td])
            self.assertEqual(rc, 0)

    def test_a_missing_command_is_exit_2(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td, {"test_setup": {"can_run_safely": True}})
            for name in ("test", "lint"):
                rc, _, err = _cli(["run", "--ledger", str(target), "--name", name])
                self.assertEqual(rc, 2)
                self.assertIn(f"no {name} command", err)

    def test_a_signal_maps_to_128_plus(self):
        with tempfile.TemporaryDirectory() as td:
            target = self._ledger(td, {"build_system": {"commands": {"k": "kill -TERM $$"}}})
            rc, _, _ = _cli(["run", "--ledger", str(target), "--name", "k", "--cwd", td])
            self.assertIn(rc, (143, 128 + 15))


def _git_repo(root: Path, branch="feat-x"):
    def git(*a):
        subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)
    git("init", "-q", "-b", branch)
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (root / "a.txt").write_text("a\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "init")
    return git


class PushGateTest(unittest.TestCase):
    """push-gate is the mechanical half of fix Step 6.5's push gate."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.repo = Path(self.td.name) / "repo"
        self.repo.mkdir()
        self.git = _git_repo(self.repo)
        self.ledger = Path(self.td.name) / "pr-42.json"
        self.led = build_ledger(pr_url=PR_URL, sources={"bug-finder": {"findings": [
            {"severity": "high", "path": "a.txt", "line": 1, "title": "One"}]}})
        self.led["findings"][0]["status"] = "committed"
        findings_ledger.write_ledger(self.ledger, self.led)

    def _gate(self, branch="feat-x", cross="false"):
        return _cli(["push-gate", "--ledger", str(self.ledger), "--head-branch", branch,
                     "--cross-repo", cross, "--cwd", str(self.repo)])

    def test_clean_tree_on_the_head_branch_may_push(self):
        rc, out, _ = self._gate()
        self.assertEqual(rc, 0)
        self.assertEqual(_kv(out), {"push": "ok", "refspec": "HEAD:refs/heads/feat-x"})

    def test_the_monitor_tracker_is_exempt(self):
        tracker = self.repo / ".claude" / "pr-monitor" / "pr-42.md"
        tracker.parent.mkdir(parents=True)
        tracker.write_text("# tracker\n")
        rc, _, _ = self._gate()
        self.assertEqual(rc, 0)

    def test_every_refusal_is_reported(self):
        (self.repo / "a.txt").write_text("changed\n")
        (self.repo / "new.txt").write_text("x\n")
        self.git("mv", "a.txt", "b.txt")
        self.led["findings"][0]["status"] = "applied"
        findings_ledger.write_ledger(self.ledger, self.led)
        rc, out, _ = self._gate(branch="main", cross="true")
        self.assertEqual(rc, 1)
        self.assertTrue(out.startswith("push=refused\n"))
        self.assertIn("fork", out)
        self.assertIn("not the PR head branch 'main'", out)
        self.assertIn("b.txt", out)
        self.assertIn("new.txt", out)
        self.assertIn("claimed or applied: F001", out)

    def test_a_git_failure_refuses(self):
        rc, out, _ = _cli(["push-gate", "--ledger", str(self.ledger), "--head-branch", "feat-x",
                           "--cross-repo", "false", "--cwd", self.td.name])
        self.assertEqual(rc, 1)
        self.assertIn("reason=git rev-parse", out)

    def test_porcelain_path_handles_renames_and_quotes(self):
        self.assertEqual(findings_ledger._porcelain_path("R  old.txt -> new.txt"), "new.txt")
        self.assertEqual(findings_ledger._porcelain_path('?? "sp ace.txt"'), "sp ace.txt")


if __name__ == "__main__":
    unittest.main()
