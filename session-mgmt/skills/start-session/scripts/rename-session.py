#!/usr/bin/env python3
"""Give a Claude Code session a durable title — the effect of the user typing `/rename`.

Usage:
    rename-session.py <session-id> <name>

There is no callable tool for `/rename`, so this writes the underlying record.
`/resume`'s picker builds its title list by scanning each session's own transcript
for `{"type":"custom-title","customTitle":...}` lines (falling back to `ai-title`
if none exist). It does NOT read ~/.claude/sessions/<pid>.json — that file only
drives the live "concurrent sessions" indicator while the process runs and is
deleted the instant it exits, so writing only there renames nothing durable.

It also retitles the terminal tab. Claude Code repaints the title itself unless
CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1 is set, so without that the tab title lasts
only until the next repaint.

Exit status is always 0: a missing name is not worth failing a session over. The
outcome is reported on stdout.
"""
import glob
import json
import os
import subprocess
import sys
import tempfile


def rename_transcript(sid, name):
    """Append the title records to this session's own transcript.

    Match by filename (<session-id>.jsonl) rather than reconstructing the
    project-dir slug — that encoding is not a stable contract.
    """
    matches = glob.glob(os.path.expanduser(f"~/.claude/projects/*/{sid}.jsonl"))
    if not matches:
        return False
    # Append, never read-modify-write: this file is being actively written by the
    # session for the rest of its life. One open(..., "a") write is a single
    # write(2) under O_APPEND, which cannot race with the process's own appends.
    with open(matches[0], "a") as f:
        f.write(json.dumps({"type": "custom-title", "customTitle": name, "sessionId": sid}) + "\n")
        f.write(json.dumps({"type": "agent-name", "agentName": name, "sessionId": sid}) + "\n")
    return True


def mirror_pid_file(sid, name):
    """Best-effort cosmetic mirror so a live concurrent-sessions view reflects the name."""
    d = os.path.expanduser("~/.claude/sessions")
    for p in glob.glob(os.path.join(d, "*.json")):
        try:
            with open(p) as f:
                j = json.load(f)
        except Exception:
            continue
        if j.get("sessionId") != sid:
            continue
        j["name"] = name
        try:
            fd, tmp = tempfile.mkstemp(dir=d)
            with os.fdopen(fd, "w") as f:
                json.dump(j, f)
            os.replace(tmp, p)
        except Exception:
            return False
        return True
    return False


def ancestor_tty(pid, ps=None):
    """The terminal device of the nearest ancestor that has one, e.g. /dev/ttys010.

    Tool subprocesses run without a controlling terminal, so /dev/tty is
    unavailable; the claude process up the tree still holds the tab's tty.
    """
    ps = ps or _ps
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        row = ps(pid)
        if not row:
            return None
        ppid, tty = row
        if tty and tty not in ("?", "??"):
            return tty if tty.startswith("/") else f"/dev/{tty}"
        pid = ppid
    return None


def _ps(pid):
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=,tty=", "-p", str(pid)],
            capture_output=True, text=True, check=False,
        ).stdout.split()
    except OSError:
        return None
    if len(out) != 2 or not out[0].isdigit():
        return None
    return int(out[0]), out[1]


def set_tab_title(name, tty):
    """Write an OSC 2 title sequence; Ghostty and most terminals show it on the tab."""
    clean = "".join(ch for ch in name if ch.isprintable())
    try:
        with open(tty, "w") as f:
            f.write(f"\033]2;{clean}\007")
    except OSError:
        return False
    return True


def main():
    if len(sys.argv) != 3 or not sys.argv[1] or not sys.argv[2]:
        print("skipping rename: need <session-id> and <name>")
        return
    sid, name = sys.argv[1], sys.argv[2]
    if rename_transcript(sid, name):
        print(f"renamed session -> {name}")
    else:
        print("no transcript file matched; skipping rename")
    if mirror_pid_file(sid, name):
        print("mirrored into the live pid file")
    tty = ancestor_tty(os.getppid())
    if tty and set_tab_title(name, tty):
        print(f"set terminal tab title on {tty}")
    else:
        print("no terminal found; tab title unchanged")


if __name__ == "__main__":
    main()
