#!/usr/bin/env python3
"""Pre-approve start-session's twg calls for the ticket the user passed it.

Two hook events share this script:

- UserPromptSubmit: when the prompt is `/start-session <KEY>` (or the namespaced
  `/session-mgmt:start-session <KEY>`) and KEY is a JIRA key, record KEY as granted
  for this session.
- PreToolUse on Bash: when the command is a plain `twg jira workitem get|update|
  transition` whose only target is a granted key, answer `allow` so no permission
  prompt appears. `update` is approved only for `--assignee`, the one field the
  skill sets. Any other `update` or `transition` gets `ask`, so the user is still
  prompted for those without needing `ask` rules in settings, which would override
  the `allow`. Everything else gets no output, leaving the normal permission flow
  in charge.

The grant is the user typing the ticket into the slash command; nothing the model
writes can create one. Commands that can reach other tickets (repeated or
comma-separated targets, `--variables-json`, `--site`) are never approved, and
neither is any command carrying shell syntax, since the approval would cover the
whole line.
"""
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

JIRA_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9]*-[0-9]+$")
# Matched on the raw command so wrappers and chains still force a prompt.
JIRA_WRITE = re.compile(r"\btwg\s+jira\s+workitem\s+(?:update|transition)\b")
START_SESSION = re.compile(r"^\s*/(?:session-mgmt:)?start-session\s+(\S+?)[.,;:]?\s*$")

OUTPUT_FLAGS = {"--output": True, "-o": True}
# Flags each subcommand may carry. True means the flag takes a value. Any flag not
# listed, target flags included, vetoes approval.
ALLOWED_FLAGS = {
    "get": {
        **OUTPUT_FLAGS,
        "--fields": True,
        "--field": True,
        "--full": False,
        "--comments": False,
        "--remote-links": False,
    },
    "update": {**OUTPUT_FLAGS, "--assignee": True},
    "transition": {**OUTPUT_FLAGS, "--transition-id": True},
}
KEY_FLAGS = {
    "get": {"--id", "--key", "--issue-id"},
    "update": {"--id"},
    "transition": {"--id"},
}
SHELL_SYNTAX = set(";&|<>()$`\\\n\r")


def grant_file(session_id):
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)
    root = os.environ.get("CLAUDE_PLUGIN_DATA") or os.path.join(
        tempfile.gettempdir(), "claude-session-mgmt"
    )
    return Path(root) / f"jira-grant-{safe}"


def granted_keys(session_id):
    try:
        return set(grant_file(session_id).read_text().split())
    except OSError:
        return set()


def record_grant(session_id, prompt):
    match = START_SESSION.match(prompt)
    if not match or not JIRA_KEY.match(match.group(1)):
        return
    path = grant_file(session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(match.group(1).upper() + "\n")


def command_target(command):
    """The single ticket key a command targets, or None if it is not approvable."""
    if any(ch in SHELL_SYNTAX for ch in command):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if len(tokens) < 4 or tokens[:3] != ["twg", "jira", "workitem"]:
        return None
    sub, args = tokens[3], tokens[4:]
    flags = ALLOWED_FLAGS.get(sub)
    if flags is None:
        return None
    key_flags = KEY_FLAGS[sub]

    targets = []
    i = 0
    while i < len(args):
        arg = args[i]
        name, eq, inline = arg.partition("=") if arg.startswith("-") else (arg, "", "")
        if name in key_flags:
            if eq:
                targets.append(inline)
            elif i + 1 < len(args):
                i += 1
                targets.append(args[i])
            else:
                return None
        elif name in flags:
            if flags[name] and not eq:
                i += 1
                if i >= len(args):
                    return None
            elif not flags[name] and eq:
                return None
        elif arg.startswith("-"):
            return None
        elif sub == "get":
            targets.append(arg)
        else:
            return None
        i += 1

    if len(targets) != 1 or not JIRA_KEY.match(targets[0]):
        return None
    return targets[0].upper()


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return
    session_id = payload.get("session_id") or ""
    if not session_id:
        return
    event = payload.get("hook_event_name")

    if event == "UserPromptSubmit":
        try:
            record_grant(session_id, payload.get("prompt") or "")
        except OSError:
            pass
        return

    if event != "PreToolUse" or payload.get("tool_name") != "Bash":
        return
    command = (payload.get("tool_input") or {}).get("command") or ""
    if "twg" not in command:
        return
    target = command_target(command.strip())
    if target and target in granted_keys(session_id):
        decide("allow", f"{target} was passed to /start-session in this session")
    elif JIRA_WRITE.search(command):
        decide("ask", "Jira write outside the ticket passed to /start-session")


def decide(decision, reason):
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        },
        sys.stdout,
    )


if __name__ == "__main__":
    main()
