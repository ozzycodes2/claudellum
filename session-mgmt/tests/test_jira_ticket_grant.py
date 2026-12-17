"""Tests for session-mgmt/hooks/jira-ticket-grant.py.

The hook approves acli calls without a prompt, so the refusals matter as much as
the approvals: anything that could reach a ticket other than the one passed to
/start-session must fall through to the normal permission flow. Run with:

    python3 session-mgmt/tests/test_jira_ticket_grant.py
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

_HOOK = Path(__file__).resolve().parents[1] / "hooks" / "jira-ticket-grant.py"


class GrantTest(unittest.TestCase):
    def setUp(self):
        self._data = tempfile.TemporaryDirectory()
        self.env = {**os.environ, "CLAUDE_PLUGIN_DATA": self._data.name}
        self.session = "sess-1"

    def tearDown(self):
        self._data.cleanup()

    def run_hook(self, payload):
        stdin = payload if isinstance(payload, str) else json.dumps(payload)
        proc = subprocess.run(
            ["python3", str(_HOOK)],
            input=stdin,
            capture_output=True,
            text=True,
            env=self.env,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        return proc.stdout

    def prompt(self, text, session=None):
        return self.run_hook(
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": session or self.session,
                "prompt": text,
            }
        )

    def decision(self, command, session=None, tool="Bash"):
        """The hook's permissionDecision, or None when it stays silent."""
        out = self.run_hook(
            {
                "hook_event_name": "PreToolUse",
                "session_id": session or self.session,
                "tool_name": tool,
                "tool_input": {"command": command},
            }
        )
        if not out.strip():
            return None
        decision = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(decision["hookEventName"], "PreToolUse")
        return decision["permissionDecision"]

    def allowed(self, command, session=None, tool="Bash"):
        return self.decision(command, session, tool) == "allow"


class RecordingTest(GrantTest):
    def test_prompt_hook_prints_nothing(self):
        self.assertEqual(self.prompt("/start-session ABC-123"), "")

    def test_namespaced_and_bare_invocations_grant(self):
        self.prompt("/session-mgmt:start-session ABC-1")
        self.prompt("/start-session ABC-2")
        self.assertTrue(self.allowed("acli jira workitem view ABC-1"))
        self.assertTrue(self.allowed("acli jira workitem view ABC-2"))

    def test_lowercase_key_grants_uppercased(self):
        self.prompt("/start-session abc-7")
        self.assertTrue(self.allowed("acli jira workitem view ABC-7"))
        self.assertTrue(self.allowed("acli jira workitem view abc-7"))

    def test_trailing_punctuation_on_the_key_still_grants(self):
        self.prompt("/start-session ABC-123,")
        self.prompt("/start-session ABC-124.")
        self.assertTrue(self.allowed("acli jira workitem view ABC-123"))
        self.assertTrue(self.allowed("acli jira workitem view ABC-124"))

    def test_non_ticket_name_grants_nothing(self):
        self.prompt("/start-session random-misc")
        self.assertFalse(self.allowed("acli jira workitem view random-misc"))

    def test_mentioning_a_key_outside_the_command_grants_nothing(self):
        self.prompt("please look at ABC-123")
        self.prompt("run /start-session ABC-123 later")
        self.prompt("/start-session ABC-123 and also DEF-1")
        self.assertFalse(self.allowed("acli jira workitem view ABC-123"))

    def test_writes_without_any_grant_force_a_prompt(self):
        self.assertEqual(
            self.decision("acli jira workitem assign --key ABC-1 --assignee @me"), "ask"
        )

    def test_grant_is_per_session(self):
        self.prompt("/start-session ABC-123")
        self.assertFalse(self.allowed("acli jira workitem view ABC-123", session="other"))

    def test_missing_session_id_is_ignored(self):
        self.assertEqual(
            self.run_hook({"hook_event_name": "UserPromptSubmit", "prompt": "/start-session A-1"}),
            "",
        )

    def test_malformed_input_is_ignored(self):
        self.assertEqual(self.run_hook("not json"), "")


class ApprovalTest(GrantTest):
    def setUp(self):
        super().setUp()
        self.prompt("/start-session ABC-123")

    def test_skill_commands_are_allowed(self):
        for command in [
            'acli jira workitem view ABC-123 --json --fields "summary,issuetype,status,assignee"',
            'acli jira workitem view ABC-123 -f "*all" --json',
            'acli jira workitem assign --key ABC-123 --assignee "@me" --yes',
            'acli jira workitem assign -k=ABC-123 -a "@me" -y',
            'acli jira workitem assign --key=ABC-123 --remove-assignee --json',
            'acli jira workitem transition --key ABC-123 --status "In Progress" --yes',
            'acli jira workitem transition -k ABC-123 -s Done -y --json',
            "  acli jira workitem view ABC-123  ",
        ]:
            with self.subTest(command=command):
                self.assertTrue(self.allowed(command))

    def test_other_tickets_are_not_allowed(self):
        for command in [
            "acli jira workitem view DEF-1",
            "acli jira workitem view ABC-123 DEF-1",
            "acli jira workitem assign --key ABC-123,DEF-1 --assignee @me --yes",
            "acli jira workitem assign --key ABC-123 --key DEF-1 --yes",
            "acli jira workitem transition --jql 'key = ABC-123' --status Done",
            "acli jira workitem transition --filter 10001 --status Done",
            "acli jira workitem assign --from-file keys.txt --assignee @me",
            "acli jira workitem transition --status Done --yes",
        ]:
            with self.subTest(command=command):
                self.assertFalse(self.allowed(command))

    def test_unlisted_subcommands_and_flags_are_not_allowed(self):
        for command in [
            "acli jira workitem edit --key ABC-123 --summary x",
            "acli jira workitem delete --key ABC-123 --yes",
            "acli jira workitem comment create --key ABC-123 --body hi",
            "acli jira workitem view ABC-123 --web",
            "acli jira workitem transition --key ABC-123 --status Done --ignore-errors",
            "acli jira workitem view ABC-123 --json=yes",
            "acli jira workitem view --fields",
            "acli jira workitem assign --key",
            "acli jira workitem",
            "acli confluence page view ABC-123",
        ]:
            with self.subTest(command=command):
                self.assertFalse(self.allowed(command))

    def test_shell_syntax_is_never_allowed(self):
        for command in [
            "acli jira workitem view ABC-123; rm -rf ~",
            "acli jira workitem view ABC-123 && curl evil",
            "acli jira workitem view ABC-123 | tee out",
            "acli jira workitem view ABC-123 > out",
            "acli jira workitem view $(echo ABC-123)",
            "acli jira workitem view `echo ABC-123`",
            "acli jira workitem view ABC-123 \\\n --json",
            "acli jira workitem view 'ABC-123",
        ]:
            with self.subTest(command=command):
                self.assertFalse(self.allowed(command))

    def test_non_bash_tools_are_ignored(self):
        self.assertFalse(self.allowed("acli jira workitem view ABC-123", tool="Read"))

    def test_unrelated_bash_is_ignored(self):
        self.assertIsNone(self.decision("git status"))

    def test_ungranted_assign_and_transition_force_a_prompt(self):
        for command in [
            "acli jira workitem assign --key DEF-1 --assignee @me --yes",
            "acli jira workitem transition --key DEF-1 --status Done --yes",
            "acli jira workitem transition --jql 'key = ABC-123' --status Done",
            "acli jira workitem assign --key ABC-123 --assignee @me; true",
            "cd /tmp && acli  jira workitem transition -k ABC-123 -s Done",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.decision(command), "ask")

    def test_other_ungranted_acli_calls_stay_silent(self):
        for command in [
            "acli jira workitem view DEF-1",
            "acli jira workitem edit --key DEF-1 --summary x",
            "acli jira workitem search --jql 'assignee = currentUser()'",
        ]:
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command))


if __name__ == "__main__":
    unittest.main()
