#!/usr/bin/env bash
# poll-pr.sh — read-only snapshot of a PR's CI + review state, emitted as one JSON
# object on stdout. Diagnostics go to stderr. Mutates NOTHING on GitHub (no fixes,
# no thread resolution — that's the caller's job).
#
# Usage:
#   poll-pr.sh <pr-number> [--repo owner/name] [--out FILE] [--bot SUBSTRING]
#   poll-pr.sh --help
#
#   --out FILE   also write the snapshot to FILE (mode 0600), for
#                `findings_ledger.py append --from FILE --check/--thread`.
#   --bot S      substring identifying the Claude review-bot author login.
#                Overrides CLAUDE_BOT; an option, because a worktree-isolated
#                session refuses a `VAR=value cmd` prefix.
#
# Env:
#   CLAUDE_BOT   the --bot default. Default: "claude-code-action". Any author
#                containing it, or ending in "[bot]", is classified as a bot;
#                everyone else human.
#
# Output JSON shape:
#   {
#     "pr": N, "repo": "owner/name", "state": "...",
#     "reviewDecision": "...", "mergeStateStatus": "...",
#     "checks": { "failing": [ {name,link,classification?} ], "pending": [ {name} ], "passing": K },
#     "threads": {
#       "bot":   [ {id,isResolved,isOutdated,author,path,line,body} ],
#       "human": [ {id,isResolved,isOutdated,author,path,line,body} ]
#     },
#     "issue_comments": [ {author,isBot,body} ]
#   }
# A failing GitHub Actions check carries `classification`: its failed log run
# through review_formatter.py's classify_ci_failure. A check whose log cannot be
# read, or that is not an Actions job, has none.
# Requires: gh (authenticated), python3.

set -uo pipefail

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  sed -n '2,35p' "$0" | sed 's/^# \{0,1\}//'
  exit 0
fi

PR="${1:-}"
shift || true
REPO=""
OUT=""
BOT="${CLAUDE_BOT:-claude-code-action}"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="${2:-}"; shift 2;;
    --out) OUT="${2:-}"; shift 2;;
    --bot) BOT="${2:-}"; shift 2;;
    *) echo "poll-pr.sh: unknown arg: $1" >&2; exit 2;;
  esac
done

[[ -z "$PR" ]] && { echo "poll-pr.sh: missing <pr-number>" >&2; exit 2; }
command -v gh >/dev/null 2>&1 || { echo "poll-pr.sh: gh not found" >&2; exit 3; }
command -v python3 >/dev/null 2>&1 || { echo "poll-pr.sh: python3 not found" >&2; exit 3; }

REPO_ARGS=(); [[ -n "$REPO" ]] && REPO_ARGS=(--repo "$REPO")
# The classifier lives in the plugin, located from this script, never from the
# working directory: that is the repository under review.
SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../scripts" && pwd)"

# Resolve owner/name for the GraphQL call.
if [[ -z "$REPO" ]]; then
  REPO="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>/dev/null)"
fi
OWNER="${REPO%%/*}"; NAME="${REPO##*/}"

# --- gather (each guarded; missing pieces degrade to empty) ------------------
CHECKS_JSON="$(gh pr checks "$PR" "${REPO_ARGS[@]}" --json name,state,bucket,link 2>/dev/null || echo '[]')"
VIEW_JSON="$(gh pr view "$PR" "${REPO_ARGS[@]}" \
  --json state,reviewDecision,mergeStateStatus,comments 2>/dev/null || echo '{}')"
THREADS_JSON="$(gh api graphql -f query='
query($owner:String!,$repo:String!,$pr:Int!){
  repository(owner:$owner,name:$repo){
    pullRequest(number:$pr){
      reviewThreads(first:100){
        nodes{
          id isResolved isOutdated
          comments(first:1){ nodes{ author{login} path line originalLine body } }
        }
      }
    }
  }
}' -F owner="$OWNER" -F repo="$NAME" -F pr="$PR" 2>/dev/null || echo '{}')"

export BOT PR REPO OUT SCRIPTS_DIR CHECKS_JSON VIEW_JSON THREADS_JSON
# -I: the working directory is the repository under review; a module planted
# there must not shadow the stdlib.
python3 -I - <<'PY'
import json, os, re, subprocess, sys, tempfile
sys.path.insert(0, os.environ["SCRIPTS_DIR"])
from review_formatter import classify_ci_failure

bot = os.environ["BOT"].lower()
def is_bot(login):
    l = (login or "").lower()
    return bot in l or l.endswith("[bot]")

def loads(s, default):
    try: return json.loads(s) if s.strip() else default
    except Exception: return default

JOB_RE = re.compile(r"/actions/runs/\d+/jobs?/(\d+)")

def classify(name, link):
    """Classify a failing Actions job from its failed-step log, or None."""
    m = JOB_RE.search(link or "")
    if not m:
        return None
    try:
        res = subprocess.run(
            ["gh", "run", "view", "--job", m.group(1), "--log-failed", "--repo", os.environ["REPO"]],
            capture_output=True, text=True, errors="replace",
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    return classify_ci_failure(res.stdout, name)

checks = loads(os.environ["CHECKS_JSON"], [])
view   = loads(os.environ["VIEW_JSON"], {})
threads_raw = loads(os.environ["THREADS_JSON"], {})

failing, pending, passing = [], [], 0
for c in checks:
    b = (c.get("bucket") or c.get("state") or "").lower()
    if b in ("fail", "failure", "error", "cancel", "cancelled", "timed_out", "action_required"):
        entry = {"name": c.get("name"), "link": c.get("link")}
        classification = classify(c.get("name"), c.get("link"))
        if classification:
            entry["classification"] = classification
        failing.append(entry)
    elif b in ("pending", "queued", "in_progress", "waiting", "expected"):
        pending.append({"name": c.get("name")})
    else:
        passing += 1

bot_t, human_t = [], []
try:
    nodes = threads_raw["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
except Exception:
    nodes = []
for t in nodes:
    cn = (t.get("comments") or {}).get("nodes") or []
    c0 = cn[0] if cn else {}
    author = ((c0.get("author") or {}).get("login")) or ""
    entry = {
        "id": t.get("id"), "isResolved": t.get("isResolved"),
        "isOutdated": t.get("isOutdated"), "author": author,
        "path": c0.get("path"), "line": c0.get("line") or c0.get("originalLine"),
        "body": (c0.get("body") or "")[:500],
    }
    (bot_t if is_bot(author) else human_t).append(entry)

issue_comments = []
for c in (view.get("comments") or []):
    login = ((c.get("author") or {}).get("login")) or c.get("authorAssociation") or ""
    issue_comments.append({"author": login, "isBot": is_bot(login),
                           "body": (c.get("body") or "")[:500]})

text = json.dumps({
    "pr": int(os.environ["PR"]), "repo": os.environ["REPO"],
    "state": view.get("state"),
    "reviewDecision": view.get("reviewDecision"),
    "mergeStateStatus": view.get("mergeStateStatus"),
    "checks": {"failing": failing, "pending": pending, "passing": passing},
    "threads": {"bot": bot_t, "human": human_t},
    "issue_comments": issue_comments,
}, indent=2)
print(text)

out = os.environ.get("OUT")
if out:
    # Atomic and owner-only: thread bodies quote the code under review.
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(out)), prefix=".poll-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, out)
    except OSError as exc:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
        print(f"poll-pr.sh: cannot write {out}: {exc}", file=sys.stderr)
        sys.exit(1)
PY
