#!/usr/bin/env python3
"""Offline inputs and outputs for `/review:review` under a ReviewBench harness.

A benchmark run has no `gh` auth and no GitHub API: the pull request arrives as
a three-dot diff file and a small `pr.json`, and the review has to land as a
`findings.json` instead of a PR comment. This script is both ends of that.

    reviewbench.py capture --diff "$RB_DIFF" --pr-json "$RB_PR_JSON" \\
        --out-dir "$OUTPUT_DIR"                       # prints the PR URL
    reviewbench.py emit --payload "$OUTPUT_DIR/review-payload.json" \\
        --pr-json "$RB_PR_JSON" --out "$RB_OUT" --agent "$RB_AGENT" \\
        --head "$RB_HEAD" --pr-number "$RB_PR_NUMBER" --base "$RB_BASE" \\
        --repo "$PWD" --passes-dir "$OUTPUT_DIR"
    reviewbench.py validate --file "$RB_OUT" --head "$RB_HEAD" \\
        --pr-number "$RB_PR_NUMBER"

`capture` writes the same `pr.diff`, `pr.files` and `pr-view.json` that
`review-pipeline init` gets from `gh` online, so every pass runs unchanged. `emit` turns the Step 7
payload into one ReviewBench finding per logical issue and refuses to write a
file the harness would reject; a missing or unreadable payload still yields an
empty, valid review, because a missing file fails the whole run.
"""
import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

DEFAULT_LIMIT = 20
MAX_MESSAGE = 2000

_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_FOUND_BY = re.compile(r"^\s*\[Found by [^\]]*\]\s*", re.IGNORECASE)
_RANGE = re.compile(r"^\s*(\d+)\s*(?:[-:]\s*(\d+))?\s*$")

_BODY_KEYS = ("body", "description", "message", "detail")
_REMEDY_KEYS = ("suggestion", "fix", "remedy", "recommendation")


def _unquote(path):
    return path[1:-1] if len(path) > 1 and path[0] == path[-1] == '"' else path


def diff_files(text):
    """List each file a unified diff touches with its added/removed line counts.

    Deleted files and pure renames count too: `gh pr diff --name-only` lists
    them, and the passes key their gates on that list.
    """
    files = []
    current = None
    in_hunk = False
    for line in text.splitlines():
        if line.startswith("diff --git "):
            head = line[len("diff --git "):]
            path = head.rsplit(" b/", 1)[-1] if " b/" in head else head
            current = {"path": _unquote(path), "additions": 0, "deletions": 0}
            files.append(current)
            in_hunk = False
        elif current is None:
            continue
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk:
            if line.startswith("+++ ") and line[4:].strip() != "/dev/null":
                target = _unquote(line[4:].split("\t", 1)[0].strip())
                current["path"] = target[2:] if target.startswith("b/") else target
            elif line.startswith("rename to "):
                current["path"] = line[len("rename to "):].strip()
        elif line.startswith("+"):
            current["additions"] += 1
        elif line.startswith("-"):
            current["deletions"] += 1
    return files


def pr_url(pr):
    repo = str(pr.get("repo") or "")
    number = pr.get("pr_number")
    if repo.startswith(("https://", "http://")):
        return f"{repo.rstrip('/')}/pull/{number}"
    return f"https://github.com/{pr.get('nwo')}/pull/{number}"


def pr_view(pr, files):
    """The `gh pr view --json` document `review-pipeline init` would capture.

    Branch names are not part of the benchmark's inputs, so the SHAs stand in
    for them.
    """
    return {
        "number": int(pr.get("pr_number")),
        "title": pr.get("title") or "",
        "url": pr_url(pr),
        "body": pr.get("body") or "",
        "baseRefName": pr.get("base"),
        "headRefName": pr.get("head"),
        "headRefOid": pr.get("head"),
        "author": {"login": ""},
        "state": "OPEN",
        "additions": sum(f["additions"] for f in files),
        "deletions": sum(f["deletions"] for f in files),
        "files": files,
        "commits": [],
    }


def normalize_path(path, repo):
    """Make a finding's path repository-relative with forward slashes.

    A `b/` prefix is git's diff prefix unless the repo really has a `b/` dir.
    """
    if not path:
        return None
    path = str(path).strip().replace("\\", "/")
    if repo:
        root = str(repo).rstrip("/") + "/"
        if path.startswith(root):
            path = path[len(root):]
    while path.startswith("./"):
        path = path[2:]
    path = path.lstrip("/")
    if path.startswith(("a/", "b/")) and not (repo and (Path(repo) / path).is_file()):
        path = path[2:]
    return path or None


def _int(value):
    if isinstance(value, bool):
        return None
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _first(finding, keys, convert=_int):
    for key in keys:
        value = convert(finding.get(key))
        if value:
            return value
    return None


def _span(finding):
    """(start, end) from whichever location keys a pass used.

    Bug-finder shape puts the END in `line` and the start in `start_line`; a
    finding that also carries `end_line` is using `line` as its start.
    """
    end = _int(finding.get("end_line"))
    if end:
        start = _first(finding, ("start_line", "line_start", "line"))
    else:
        end = _first(finding, ("line", "line_end"))
        start = _first(finding, ("start_line", "line_start")) or end
    if not end:
        m = _RANGE.match(str(finding.get("lines") or ""))
        if m:
            start, end = int(m.group(1)), int(m.group(2) or m.group(1))
    if not (start and end):
        return None
    return (start, end) if start <= end else (end, start)


def _text(value):
    return " ".join(str(value).split()) if value else ""


def _message(finding):
    title = _text(_FOUND_BY.sub("", str(finding.get("title") or "")))
    body = _text(_first(finding, _BODY_KEYS, convert=lambda v: v if isinstance(v, str) else None))
    remedy = _text(_first(finding, _REMEDY_KEYS, convert=lambda v: v if isinstance(v, str) else None))
    if not (title or body):
        return None
    message = f"{title}: {body}" if title and body else title or body
    if remedy:
        message = f"{message} Fix: {remedy}"
    if len(message) > MAX_MESSAGE:
        message = message[: MAX_MESSAGE - 3].rstrip() + "..."
    return message


def _line_count(repo, path):
    target = Path(repo) / path
    if not target.is_file():
        return 0
    with open(target, encoding="utf-8", errors="replace") as fh:
        return sum(1 for _ in fh)


def _payload_findings(payload):
    yield from payload.get("findings") or []
    for section in payload.get("sections") or []:
        if isinstance(section, dict):
            yield from section.get("findings") or []


def convert(payload, agent, limit=DEFAULT_LIMIT, repo=None):
    """ReviewBench findings from a review payload, most severe first.

    A finding without a file and line cannot be matched, so it is dropped; so
    is one pointing at a file absent at head. The same issue reported by two
    passes collapses to its most severe report.
    """
    best = {}
    order = []
    for f in _payload_findings(payload):
        if not isinstance(f, dict):
            continue
        path = normalize_path(f.get("path") or f.get("file"), repo)
        span = _span(f)
        message = _message(f)
        if not (path and span and message):
            continue
        start, end = span
        if repo:
            count = _line_count(repo, path)
            if start > count:
                continue
            end = min(end, count)
        rank = _SEVERITY_RANK.get(str(f.get("severity") or "").lower(), len(_SEVERITY_RANK))
        title = _text(_FOUND_BY.sub("", str(f.get("title") or ""))).lower()
        key = (path, start, end, title or message.lower())
        entry = {"file": path, "start_line": start, "end_line": end, "message": message, "producer": agent}
        if key not in best:
            order.append(key)
        elif (best[key][0], -len(best[key][1]["message"])) <= (rank, -len(message)):
            continue
        best[key] = (rank, entry)
    ranked = sorted(order, key=lambda k: best[k][0])
    return [best[k][1] for k in ranked[:limit]]


def _finding_error(i, f, agent):
    where = f"findings[{i}]"
    if not isinstance(f, dict):
        return f"{where}: not an object"
    path = f.get("file")
    if not isinstance(path, str) or not path or path.startswith(("/", "./")) or "\\" in path:
        return f"{where}: file must be repository-relative, got {path!r}"
    start, end = f.get("start_line"), f.get("end_line")
    if not all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in (start, end)):
        return f"{where}: start_line/end_line must be positive integers"
    if start > end:
        return f"{where}: start_line {start} is after end_line {end}"
    if not isinstance(f.get("message"), str) or not f["message"].strip():
        return f"{where}: message is empty"
    if f.get("producer") != agent:
        return f"{where}: producer {f.get('producer')!r} is not agent {agent!r}"
    return None


def validate(doc, head, pr_number):
    """Every reason the harness would reject `doc`; empty when it is valid."""
    if not isinstance(doc, dict):
        return ["document is not an object"]
    errors = []
    pr = doc.get("pr") if isinstance(doc.get("pr"), dict) else {}
    if pr.get("head") != head:
        errors.append(f"pr.head {pr.get('head')!r} != RB_HEAD {head!r}")
    number = pr.get("pr_number")
    if isinstance(number, bool) or number != pr_number:
        errors.append(f"pr.pr_number {number!r} != RB_PR_NUMBER {pr_number!r}")
    agent = doc.get("agent")
    if not isinstance(agent, str) or not agent:
        errors.append("agent is empty")
    findings = doc.get("findings")
    if not isinstance(findings, list):
        return errors + ["findings is not a list"]
    for i, f in enumerate(findings):
        error = _finding_error(i, f, agent)
        if error:
            errors.append(error)
    return errors


def _load_payload(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"reviewbench: payload unreadable ({exc}); writing an empty review", file=sys.stderr)
        return {}
    if not isinstance(payload, dict):
        print("reviewbench: payload is not an object; writing an empty review", file=sys.stderr)
        return {}
    return payload


def _cmd_capture(args):
    text = Path(args.diff).read_text(encoding="utf-8", errors="replace")
    pr = json.loads(Path(args.pr_json).read_text(encoding="utf-8"))
    files = diff_files(text)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "pr.diff").write_text(text, encoding="utf-8")
    (out / "pr.files").write_text("".join(f["path"] + "\n" for f in files), encoding="utf-8")
    (out / "pr-view.json").write_text(json.dumps(pr_view(pr, files), indent=2), encoding="utf-8")
    print(pr_url(pr))
    return 0


def copy_passes(src, out):
    """Copy every top-level `*.json` in `src` to a `passes/` dir beside `out`.

    The harness traces each emitted finding back to the pass that raised it
    from these copies. Best effort: a failed copy costs the trace, never the
    review, so it warns and carries on.
    """
    dest = Path(out).parent / "passes"
    try:
        dest.mkdir(parents=True, exist_ok=True)
        paths = sorted(Path(src).glob("*.json"))
        for path in paths:
            shutil.copyfile(path, dest / path.name)
    except OSError as exc:
        print(f"reviewbench: copying pass outputs failed ({exc})", file=sys.stderr)
        return 0
    return len(paths)


def _cmd_emit(args):
    if args.passes_dir:
        # Copied first, so an emit that fails validation still leaves a trace.
        copy_passes(args.passes_dir, args.out)
    pr = json.loads(Path(args.pr_json).read_text(encoding="utf-8"))
    pr_number = int(args.pr_number)
    findings = convert(_load_payload(args.payload), args.agent, limit=args.max, repo=args.repo)
    doc = {
        "pr": {
            "repo": pr.get("repo"),
            "pr_number": pr_number,
            "base": args.base or pr.get("base"),
            "head": args.head,
        },
        "agent": args.agent,
        "findings": findings,
    }
    errors = validate(doc, head=args.head, pr_number=pr_number)
    if errors:
        for error in errors:
            print(f"reviewbench: {error}", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, out)
    print(f"reviewbench: wrote {len(findings)} finding(s) to {out}", file=sys.stderr)
    return 0


def _cmd_validate(args):
    try:
        doc = json.loads(Path(args.file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"reviewbench: {args.file}: {exc}", file=sys.stderr)
        return 1
    errors = validate(doc, head=args.head, pr_number=int(args.pr_number))
    for error in errors:
        print(f"reviewbench: {error}", file=sys.stderr)
    if not errors:
        print(f"reviewbench: {args.file} is valid", file=sys.stderr)
    return 1 if errors else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("capture", help="write pr.diff, pr.files, pr-view.json from RB_* inputs")
    c.add_argument("--diff", required=True)
    c.add_argument("--pr-json", required=True)
    c.add_argument("--out-dir", required=True)

    e = sub.add_parser("emit", help="convert review-payload.json to findings.json")
    e.add_argument("--payload", required=True)
    e.add_argument("--pr-json", required=True)
    e.add_argument("--out", required=True)
    e.add_argument("--agent", required=True)
    e.add_argument("--head", required=True)
    e.add_argument("--pr-number", required=True)
    e.add_argument("--base")
    e.add_argument("--repo", help="checkout at head; drops and clamps ranges against it")
    e.add_argument("--max", type=int, default=DEFAULT_LIMIT)
    e.add_argument("--passes-dir", help="session output dir whose *.json to copy to passes/ beside --out")

    v = sub.add_parser("validate", help="check a findings.json against the contract")
    v.add_argument("--file", required=True)
    v.add_argument("--head", required=True)
    v.add_argument("--pr-number", required=True)

    args = ap.parse_args(argv)
    return {"capture": _cmd_capture, "emit": _cmd_emit, "validate": _cmd_validate}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
