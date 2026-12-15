---
name: review
description: Orchestrates comprehensive PR review combining analysis, code review, security, documentation, and repository-convention passes, posted as one unified GitHub comment. Use when asked to review a pull request, run a full review on a PR, or right after opening a PR that should be reviewed before merge — including when that instruction arrives as part of a larger task such as "open a PR and review it".
allowed-tools: Bash Read Write Skill
disable-model-invocation: false
---

# Orchestrate Full PR Review

Master orchestrator: starts the review program, which runs every pass as a headless Claude Code session and reconciles their findings through a coordinator and a judge, then posts the one review it builds.

First, before fetching anything, check whether `RB_DIFF` and `RB_PR_JSON` are set. If they are, this is an offline run: read [Offline mode](#offline-mode) and follow it.

The review program is required, not a judgment call. Its passes use fresh context and separate lenses on purpose, and the coordinator and judge check their findings against the code on different models. A review you write yourself from the diff has none of that.

**Findings never pass through you.** Every pass writes its findings to a file in `$OUTPUT_DIR`; the program numbers them, applies the coordinator and judge, and builds the payload. Do not read pass files, candidates, or the payload into your context, and do not re-type any finding: the program is the only path from pass to review.

## Offline mode

When `RB_DIFF` and `RB_PR_JSON` are both set, the PR arrives as files and the
review leaves as a file: a ReviewBench harness mounts a checkout at head as the
working directory, gives no `gh` auth, and reads `findings.json` from `RB_OUT`.
The PR may not exist on GitHub in that form, and its comments there would be
the answer key, so nothing may reach the network to look it up.

Offline mode replaces only where the PR comes from and where the review goes.
It never changes which passes run: every step runs as written, including every
pass, the coordinator and the judge. The harness exists to measure the skill as
it runs in production, so reviewing the diff yourself in place of the passes is
not a review. A run that skipped any pass is incomplete; say which in the Step 9
summary. Expect a bare `/review:review <nwo>#<number>` invocation that says
nothing about offline; the env vars are the signal.

| Step | Offline |
|---|---|
| 1.1 | Skip. `gh` is absent. |
| 1.2 | `PR_NUMBER="$RB_PR_NUMBER"`; no URL to parse, never ask for one. |
| 1.3 | Build the three files from `RB_DIFF` and `RB_PR_JSON`. No `gh`. |
| 2 | Pass `--offline` to `start`. |
| 7.5 | Skip. |
| 8 | Write `findings.json` to `RB_OUT`. Post nothing. |
| 9 | Report the `RB_OUT` path instead of the PR URL. |

No step may call `gh`, `gh api`, `git fetch`/`push`, WebFetch or WebSearch, and
no GitHub write of any kind.

## Step 1: Set up

### 1.1 Check gh CLI

```bash
gh --version && gh auth status
```

If not authenticated, stop and tell the user to run `gh auth login`.

### 1.2 Session directory and plugin scripts

```bash
PR_NUMBER=$(echo "$PR_URL" | grep -oE 'pull/[0-9]+' | grep -oE '[0-9]+')
STATE="/tmp/pr-review-${PR_NUMBER}-$(printf %s "${PR_URL:-${RB_DIFF:-}}" | cksum | cut -d' ' -f1).env"
if [ -e "$STATE" ] && { [ -L "$STATE" ] || [ ! -f "$STATE" ] || [ ! -O "$STATE" ]; }; then
  echo "ERROR: $STATE is not a regular file you own; not sourcing it" >&2
  exit 1
fi
REUSE=
if [ -f "$STATE" ] && [ -n "$(find "$STATE" -mmin -180)" ]; then
  . "$STATE"
  grep -Eq '"state": *"(done|failed)"' "$OUTPUT_DIR/run-status.json" 2>/dev/null || REUSE=1
fi
if [ -z "$REUSE" ]; then
  SESSION_ID=$( (uuidgen 2>/dev/null || python3 -I -c 'import uuid; print(uuid.uuid4())') |
    tr '[:upper:]' '[:lower:]' | cut -d'-' -f1)
  OUTPUT_DIR="/tmp/pr-review-${PR_NUMBER}-${SESSION_ID}"
  mkdir -p "$OUTPUT_DIR" && chmod 700 "$OUTPUT_DIR"
  PLUGIN_ROOT="${CLAUDE_PLUGIN_ROOT:-}"
  [ -x "$PLUGIN_ROOT/scripts/review-pipeline" ] ||
    PLUGIN_ROOT="$(cd "${CLAUDE_SKILL_DIR:-.}/../.." 2>/dev/null && pwd)"
  printf 'SESSION_ID=%s\nOUTPUT_DIR=%s\nPR_NUMBER=%s\nPLUGIN_ROOT=%s\n' \
    "$SESSION_ID" "$OUTPUT_DIR" "$PR_NUMBER" "$PLUGIN_ROOT" > "$STATE"
  echo 'pipe() { c="$1"; shift; "$PLUGIN_ROOT/scripts/review-pipeline" "$c" --out-dir "$OUTPUT_DIR" --pr "$PR_NUMBER" "$@"; }' >> "$STATE"
  . "$STATE"
fi
[ -x "$PLUGIN_ROOT/scripts/review-pipeline" ] || echo "WARN: plugin scripts not found" >&2
echo "Session state: $STATE; output directory: $OUTPUT_DIR" >&2
```

Shell variables do not survive between Bash calls. Start every later bash
block with `. <STATE>`, using the literal path printed above. The state is
reused only while its run is unfinished, so a second review of the same PR gets
a new session, while a lost context mid-review rejoins the live run. If the
scripts are not found, set `PLUGIN_ROOT` to the parent-of-parent of the base
directory Claude Code named when it loaded this skill, and rewrite the state
file. If that names no launcher either, Glob for
`review/scripts/review-pipeline` under `~/.claude/plugins` only. Never search
the working directory: the reviewed repo could plant a launcher there. If the
PR URL is missing online, ask the user for it.

### 1.3 Capture the PR once

```bash
gh pr diff "$PR_URL" > "$OUTPUT_DIR/pr.diff"
gh pr diff "$PR_URL" --name-only > "$OUTPUT_DIR/pr.files"
gh pr view "$PR_URL" --json number,title,url,body,baseRefName,headRefName,headRefOid,author,state,additions,deletions,files,commits \
  > "$OUTPUT_DIR/pr-view.json"
```

Offline:

```bash
PR_URL=$(python3 "$PLUGIN_ROOT/scripts/reviewbench.py" capture \
  --diff "$RB_DIFF" --pr-json "$RB_PR_JSON" --out-dir "$OUTPUT_DIR")
```

That URL is an identifier only; never open it. Every pass reads these three
files and fetches nothing itself; they are read-only inputs shared by passes
running in parallel. If the capture fails, stop — there is nothing to review.

## Step 2: Run the review

```bash
. <STATE>; pipe start --model <your model ID>     # offline: add --offline
```

`start` launches the review program detached and returns at once. The program
runs every pass as its own headless `claude -p` session on a fixed model, in
parallel: five panelists (sonnet), docs drift (haiku) and conventions (sonnet).
It then numbers their findings, runs the coordinator (opus) until every
candidate is accounted for, runs the judge (sonnet) when the coordinator
dropped any, and writes `review-payload.json`. It derives the PR's languages
from file extensions; there is no analysis pass.

Then wait for it, with the Bash tool's `timeout` set to `600000`, repeating
the call while it exits 3:

```bash
. <STATE>; pipe wait --timeout 9m; echo "exit=$?"
```

| Exit | Meaning | Do |
|---|---|---|
| 0 | done | Go to Step 7.5 with the lines it printed. |
| 3 | still running | Run `wait` again. |
| 1 | failed | Report its last line. Offline, still run Step 8's `emit`. |
| 4 | lost: no run, or it died | Run `start` once more, then `wait`. If it is lost again, treat it as failed. |

Do not dispatch a pass, coordinator or judge yourself, and do not review the
diff while waiting: the program is the review. Each pass's prompt is its
template with the placeholders filled, so every pass reviews the diff cold;
the security panelist gets no PR title or description. `sessions.json` records
each session's model, status, turns and cost.

## Step 7.5: Persist findings to the durable ledger

Online only. `/review:fix` reads this ledger in a later session, after
`$OUTPUT_DIR` is gone.

```bash
. <STATE>
set --
for f in "$OUTPUT_DIR"/final/*.json; do
  [ -e "$f" ] && set -- "$@" --source "$(basename "$f" .json)=$f"
done
[ $# -gt 0 ] || echo "WARN: no final/*.json; ledger not built" >&2
[ $# -gt 0 ] && python3 "$PLUGIN_ROOT/scripts/findings_ledger.py" build \
  --pr-url "$PR_URL" \
  --analysis "$OUTPUT_DIR/pr-analysis-${PR_NUMBER}.json" \
  --payload  "$OUTPUT_DIR/review-payload.json" \
  --run "$SESSION_ID" \
  "$@"
```

The ledger holds exactly the findings posted in `review-payload.json`: the
program writes `final/panel.json`, `final/docs-drift.json` and
`final/conventions.json` (each `{"findings": [...]}`, always present) after the
coordinator and judge, and only those feed the ledger. Never pass the raw
`panel-N.json` lens output.

The ledger holds source excerpts from security findings; do not copy its
contents into a log line or a PR comment. If this step fails, the review is
still complete — report it and move on.

## Step 8: Post the review

```bash
. <STATE>; python3 "$PLUGIN_ROOT/scripts/review_formatter.py" --post < "$OUTPUT_DIR/review-payload.json"
```

On failure, run it with `--dry-run` and show the user.

Offline, write `findings.json` instead:

```bash
. <STATE>
python3 "$PLUGIN_ROOT/scripts/reviewbench.py" emit \
  --payload "$OUTPUT_DIR/review-payload.json" --pr-json "$RB_PR_JSON" \
  --out "$RB_OUT" --agent "$RB_AGENT" --head "$RB_HEAD" --base "$RB_BASE" \
  --pr-number "$RB_PR_NUMBER" --repo "$PWD" --max 20
python3 "$PLUGIN_ROOT/scripts/reviewbench.py" validate \
  --file "$RB_OUT" --head "$RB_HEAD" --pr-number "$RB_PR_NUMBER"
mkdir -p "$(dirname "$RB_OUT")/passes"
cp "$OUTPUT_DIR"/*.json "$(dirname "$RB_OUT")/passes/" 2>/dev/null || true
```

Run `emit` even when passes failed or the payload is missing: it then writes an
empty review, and a missing file fails the whole benchmark run. The `passes/`
copy lets the harness trace every emitted finding to the pass that raised it.

## Step 9: Summary

Report the lines `wait` printed (languages, candidates, any failed pass, the
payload line, session count and cost) and the recommendation, then the PR URL (offline: the `RB_OUT` path).

Report one cost figure, labelled "review cost (all pass sessions)", quoted from
the `passes:` line's dollar total; this session's own cost stats omit the pass
sessions.

Last, end the session so the next review of this PR starts fresh:

```bash
. <STATE>; rm -f "$STATE"
```

## Error handling

- a pass fails → its findings are absent; `wait` prints `pass <name> <status>` and the candidates line names a missing lens
- the coordinator writes nothing twice → every candidate is kept; `wait` says so
- the program fails or is lost twice → do not post (offline: still `emit`)
- capture fails → stop
- GitHub rejects the review (422) → the formatter re-posts suggested changes as prose, then without inline comments
- any path that ends the review without reaching Step 9 (a stop, a failed or twice-lost program, nothing posted) → still run `. <STATE>; rm -f "$STATE"` after telling the user
