"""Tests for session-mgmt/hooks/jira-ticket-grant.py.

The hook approves twg calls without a prompt, so the refusals matter as much as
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
        self.assertTrue(self.allowed("twg jira workitem get ABC-1"))
        self.assertTrue(self.allowed("twg jira workitem get ABC-2"))

    def test_lowercase_key_grants_uppercased(self):
        self.prompt("/start-session abc-7")
        self.assertTrue(self.allowed("twg jira workitem get ABC-7"))
        self.assertTrue(self.allowed("twg jira workitem get abc-7"))

    def test_trailing_punctuation_on_the_key_still_grants(self):
        self.prompt("/start-session ABC-123,")
        self.prompt("/start-session ABC-124.")
        self.assertTrue(self.allowed("twg jira workitem get ABC-123"))
        self.assertTrue(self.allowed("twg jira workitem get ABC-124"))

    def test_non_ticket_name_grants_nothing(self):
        self.prompt("/start-session random-misc")
        self.assertFalse(self.allowed("twg jira workitem get random-misc"))

    def test_mentioning_a_key_outside_the_command_grants_nothing(self):
        self.prompt("please look at ABC-123")
        self.prompt("run /start-session ABC-123 later")
        self.prompt("/start-session ABC-123 and also DEF-1")
        self.assertFalse(self.allowed("twg jira workitem get ABC-123"))

    def test_writes_without_any_grant_force_a_prompt(self):
        self.assertEqual(
            self.decision("twg jira workitem update --id ABC-1 --assignee me"), "ask"
        )

    def test_grant_is_per_session(self):
        self.prompt("/start-session ABC-123")
        self.assertFalse(self.allowed("twg jira workitem get ABC-123", session="other"))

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
            'twg jira workitem get ABC-123 -o json --fields "summary,issuetype,status,assignee"',
            "twg jira workitem get ABC-123 --full --output=json",
            "twg jira workitem get --id ABC-123 --comments --remote-links",
            "twg jira workitem get --key=ABC-123 --field customfield_10001",
            "twg jira workitem get --issue-id ABC-123",
            "twg jira workitem update --id ABC-123 --assignee me -o json",
            "twg jira workitem update --id=ABC-123 --assignee=none",
            'twg jira workitem transition --id ABC-123 --transition-id "In Progress" -o json',
            "twg jira workitem transition --id ABC-123",
            "  twg jira workitem get ABC-123  ",
        ]:
            with self.subTest(command=command):
                self.assertTrue(self.allowed(command))

    def test_other_tickets_are_not_allowed(self):
        for command in [
            "twg jira workitem get DEF-1",
            "twg jira workitem get ABC-123 DEF-1",
            "twg jira workitem get ABC-123 --id DEF-1",
            "twg jira workitem get ABC-123,DEF-1",
            "twg jira workitem update --id ABC-123,DEF-1 --assignee me",
            "twg jira workitem update --id ABC-123 --id DEF-1 --assignee me",
            "twg jira workitem transition --id ABC-123 --id DEF-1 --transition-id Done",
            "twg jira workitem transition --transition-id Done",
            "twg jira workitem get --variables-json '{\"key\":\"DEF-1\"}' ABC-123",
            "twg jira workitem get ABC-123 --site other.atlassian.net",
        ]:
            with self.subTest(command=command):
                self.assertFalse(self.allowed(command))

    def test_unlisted_subcommands_and_flags_are_not_allowed(self):
        for command in [
            "twg jira workitem update --id ABC-123 --summary x",
            "twg jira workitem update --id ABC-123 --assignee me --status Done",
            "twg jira workitem update ABC-123 --assignee me",
            "twg jira workitem delete --id ABC-123",
            "twg jira workitem comment create --id ABC-123 --body hi",
            "twg jira workitem transition --id ABC-123 --transition-id Done --transition-comment x",
            "twg jira workitem transition --id ABC-123 --transition-id Done --field resolution=Done",
            "twg jira workitem transition ABC-123 --transition-id Done",
            "twg jira workitem get ABC-123 --web",
            "twg jira workitem get ABC-123 --full=yes",
            "twg jira workitem get --fields",
            "twg jira workitem update --id",
            "twg jira workitem",
            "twg confluence content get ABC-123",
            "acli jira workitem view ABC-123",
        ]:
            with self.subTest(command=command):
                self.assertFalse(self.allowed(command))

    def test_shell_syntax_is_never_allowed(self):
        for command in [
            "twg jira workitem get ABC-123; rm -rf ~",
            "twg jira workitem get ABC-123 && curl evil",
            "twg jira workitem get ABC-123 | tee out",
            "twg jira workitem get ABC-123 > out",
            "twg jira workitem get $(echo ABC-123)",
            "twg jira workitem get `echo ABC-123`",
            "twg jira workitem get ABC-123 \\\n -o json",
            "twg jira workitem get 'ABC-123",
        ]:
            with self.subTest(command=command):
                self.assertFalse(self.allowed(command))

    def test_non_bash_tools_are_ignored(self):
        self.assertFalse(self.allowed("twg jira workitem get ABC-123", tool="Read"))

    def test_unrelated_bash_is_ignored(self):
        self.assertIsNone(self.decision("git status"))

    def test_ungranted_update_and_transition_force_a_prompt(self):
        for command in [
            "twg jira workitem update --id DEF-1 --assignee me",
            "twg jira workitem update --id ABC-123 --summary x",
            "twg jira workitem transition --id DEF-1 --transition-id Done",
            "twg jira workitem update --id ABC-123 --assignee me; true",
            "cd /tmp && twg  jira workitem transition --id ABC-123 --transition-id Done",
        ]:
            with self.subTest(command=command):
                self.assertEqual(self.decision(command), "ask")

    def test_other_ungranted_twg_calls_stay_silent(self):
        for command in [
            "twg jira workitem get DEF-1",
            "twg jira workitem comment create --id DEF-1 --body x",
            "twg jira workitem query --jql 'assignee = currentUser()'",
        ]:
            with self.subTest(command=command):
                self.assertIsNone(self.decision(command))


if __name__ == "__main__":
    unittest.main()
