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

**Findings never pass through you.** Every pass writes its findings to a file in `<OUTPUT_DIR>`; the program numbers them, applies the coordinator and judge, and builds the payload. Do not read pass files, candidates, or the payload into your context, and do not re-type any finding: the program is the only path from pass to review.

## Running the commands

Each command below is one simple command with literal arguments. Run it as
written, one per Bash call, with every `<PLACEHOLDER>` replaced by its literal
value. Do not add `;`, `&&`, `|`, `>`, `<`, `$(…)`, shell variables or
heredocs, and do not wrap a command in another to save a call. A Claude Code
session isolated in a worktree refuses any Bash call it cannot prove stays in
the worktree, and the review must run there too. Single-quote a value that
contains spaces or shell metacharacters.

| Placeholder | Value | Where it comes from |
|---|---|---|
| `<PLUGIN_ROOT>` | this plugin's directory | Step 1.2 |
| `<PR_URL>` | the PR's URL | the user's request; then init's `pr_url=` line |
| `<OUTPUT_DIR>` | the session directory | init's `output_dir=` line |
| `<PR_NUMBER>` | the PR number | init's `pr_number=` line |
| `<SESSION_ID>` | the session id | init's `session_id=` line |
| `<REPO>` | the checkout under review | init's `repo=` line |
| `<MODEL>` | your own model ID | your system prompt |
| `<RB_DIFF>`, `<RB_PR_JSON>`, `<RB_OUT>`, `<RB_AGENT>`, `<RB_HEAD>`, `<RB_BASE>` | the ReviewBench inputs | offline only: init's `rb_diff=` … `rb_base=` lines |

Run Python as `python3 -I`: the working directory is the PR's checkout, and
`-I` keeps a module planted there from loading.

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
| 1.2 | Run `init` without `--pr-url`. It reads `RB_DIFF`, `RB_PR_JSON` and `RB_PR_NUMBER` itself, prints `mode=offline` and the `rb_*` values. Never ask for a URL. |
| 1.3 | Build the three files from `<RB_DIFF>` and `<RB_PR_JSON>` with `reviewbench.py capture`. No `gh`. |
| 2 | Pass `--offline` to `start`. |
| 7.5 | Skip. |
| 8 | Write `findings.json` to `<RB_OUT>`. Post nothing. |
| 9 | Report the `<RB_OUT>` path instead of the PR URL. Run `end` without `--pr-url`. |

No step may call `gh`, `gh api`, `git fetch`/`push`, WebFetch or WebSearch, and
no GitHub write of any kind.

## Step 1: Set up

### 1.1 Check gh CLI

```bash
gh auth status
```

If `gh` is missing or not authenticated, stop and tell the user to run
`gh auth login`.

### 1.2 Session

`<PLUGIN_ROOT>` is the parent-of-parent of the base directory Claude Code named
when it loaded this skill: that directory ends in `skills/review`, so drop
those two components. Write the result out as an absolute path, without `..`.

```bash
<PLUGIN_ROOT>/scripts/review-pipeline init --pr-url <PR_URL>
```

Offline, drop `--pr-url <PR_URL>`. If the PR URL is missing online, ask the
user for it.

`init` joins this PR's unfinished review or starts a new session, and online
it captures the PR (Step 1.3). It prints one `key=value` per line:

```text
mode=online
session=new
pr_number=123
pr_url=https://github.com/acme/widgets/pull/123
session_id=1a2b3c4d
output_dir=/tmp/pr-review-123-1a2b3c4d
state=/tmp/pr-review-123-0123456789ab.env
repo=/path/to/checkout
```

Keep these lines: every later step quotes them. Offline, `pr_url` is absent and
`rb_diff=` through `rb_base=` follow. `session=reused` means a lost context
rejoined a live run; a finished run is never reused, so a second review of the
same PR gets a new session.

If `init` exits 1, report its `error:` line and stop. A state file that is a
symlink, not a regular file, or owned by another user is refused; tell the user
its path rather than removing it. If the launcher itself is not found, Glob for
`review/scripts/review-pipeline` under `~/.claude/plugins` only and use that
plugin's directory. Never search the working directory: the reviewed repo could
plant a launcher there.

### 1.3 Capture the PR once

Online, `init` already wrote `pr.diff`, `pr.files` and `pr-view.json` to
`<OUTPUT_DIR>` with `gh`. Offline, write them from the ReviewBench inputs:

```bash
python3 -I <PLUGIN_ROOT>/scripts/reviewbench.py capture --diff <RB_DIFF> --pr-json <RB_PR_JSON> --out-dir <OUTPUT_DIR>
```

It prints a PR URL. That URL is an identifier only; never open it. Every pass
reads these three files and fetches nothing itself; they are read-only inputs
shared by passes running in parallel. If the capture fails, stop — there is
nothing to review.

## Step 2: Run the review

```bash
<PLUGIN_ROOT>/scripts/review-pipeline start --out-dir <OUTPUT_DIR> --pr <PR_NUMBER> --model <MODEL>
```

Offline, add `--offline`.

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
<PLUGIN_ROOT>/scripts/review-pipeline wait --out-dir <OUTPUT_DIR> --timeout 9m
```

The Bash tool reports a non-zero exit code with the output; no code means 0.

| Exit | Last line | Meaning | Do |
|---|---|---|---|
| 0 | `payload: …` | done | Go to Step 7.5 with the lines it printed. |
| 3 | `still running: …` | still running | Run `wait` again. |
| 1 | `failed: …` | failed | Report its last line. Offline, still run Step 8's `emit`. |
| 4 | `no run started` or `… exited during …` | lost: no run, or it died | Run `start` once more, then `wait`. If it is lost again, treat it as failed. |

Do not dispatch a pass, coordinator or judge yourself, and do not review the
diff while waiting: the program is the review. Each pass's prompt is its
template with the placeholders filled, so every pass reviews the diff cold;
the security panelist gets no PR title or description. `sessions.json` records
each session's model, status, turns and cost.

## Step 7.5: Persist findings to the durable ledger

Online only. `/review:fix` reads this ledger in a later session, after
`<OUTPUT_DIR>` is gone.

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py build --pr-url <PR_URL> --analysis <OUTPUT_DIR>/pr-analysis-<PR_NUMBER>.json --payload <OUTPUT_DIR>/review-payload.json --run <SESSION_ID> --final-dir <OUTPUT_DIR>/final
```

The ledger holds exactly the findings posted in `review-payload.json`: the
program writes `final/panel.json`, `final/docs-drift.json` and
`final/conventions.json` (each `{"findings": [...]}`, always present) after the
coordinator and judge, and `--final-dir` adds each as a source named for its
file. Never pass the raw `panel-N.json` lens output. With no `final/*.json` it
warns `ledger not built` and exits 1.

The ledger holds source excerpts from security findings; do not copy its
contents into a log line or a PR comment. If this step fails, the review is
still complete — report it and move on.

## Step 8: Post the review

```bash
python3 -I <PLUGIN_ROOT>/scripts/review_formatter.py --post --payload <OUTPUT_DIR>/review-payload.json
```

On failure, run it with `--dry-run` in place of `--post` and show the user.

Offline, write `findings.json` instead, then check it:

```bash
python3 -I <PLUGIN_ROOT>/scripts/reviewbench.py emit --payload <OUTPUT_DIR>/review-payload.json --pr-json <RB_PR_JSON> --out <RB_OUT> --agent <RB_AGENT> --head <RB_HEAD> --base <RB_BASE> --pr-number <PR_NUMBER> --repo <REPO> --max 20 --passes-dir <OUTPUT_DIR>
```

```bash
python3 -I <PLUGIN_ROOT>/scripts/reviewbench.py validate --file <RB_OUT> --head <RB_HEAD> --pr-number <PR_NUMBER>
```

Drop `--base <RB_BASE>` when `rb_base=` is empty. Run `emit` even when passes
failed or the payload is missing: it then writes an empty review, and a missing
file fails the whole benchmark run. `--passes-dir` copies the session's
`*.json` into `passes/` beside `<RB_OUT>`, so the harness can trace every
emitted finding to the pass that raised it.

## Step 9: Summary

Report the lines `wait` printed (languages, candidates, any failed pass, the
payload line, session count and cost) and the recommendation, then the PR URL (offline: the `<RB_OUT>` path).

Report one cost figure, labelled "review cost (all pass sessions)", quoted from
the `passes:` line's dollar total; this session's own cost stats omit the pass
sessions.

Last, end the session so the next review of this PR starts fresh:

```bash
<PLUGIN_ROOT>/scripts/review-pipeline end --pr-url <PR_URL>
```

Offline, drop `--pr-url <PR_URL>`. `end` removes only the state file;
`<OUTPUT_DIR>` stays as the run's record.

## Error handling

- a pass fails → its findings are absent; `wait` prints `pass <name> <status>` and the candidates line names a missing lens
- the coordinator writes nothing twice → every candidate is kept; `wait` says so
- the program fails or is lost twice → do not post (offline: still `emit`)
- `init` or the capture fails → stop
- GitHub rejects the review (422) → the formatter re-posts suggested changes as prose, then without inline comments
- any path that ends the review without reaching Step 9 (a stop, a failed or twice-lost program, nothing posted) → still run Step 9's `end` after telling the user, if `init` succeeded
