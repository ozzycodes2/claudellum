---
name: monitor-pr
description: Continuously watch a GitHub PR (usually one Claude just opened) for CI failures and new review comments, and drive fixes as they arrive. Use when the user says "monitor this PR", "watch PR #45", "watch the PR for comments and check failures", "address review comments as they come along", "keep an eye on CI and fix failures", or after opening a PR and wanting it shepherded to green. Polls on an interval (drive with /loop), appends each finding to the durable findings ledger, delegates every edit and commit to /review:fix, pushes what it commits, resolves the bot review threads it addresses, and deletes the tracker once everything is handled. Gates suggestions and human comments for user confirmation instead of acting blindly.
allowed-tools: Bash Read Write Edit Skill ScheduleWakeup TaskCreate TaskUpdate
disable-model-invocation: true
---

# Monitor PR

Shepherd a Claude-authored PR to green without a human babysitting the tab. On a
repeating interval, poll the PR for **CI failures** and **new review comments**;
whatever is actionable becomes a ledger finding, is fixed and committed by
`/review:fix`, is pushed, and — for the bot's own review threads — gets resolved.
Suggestions and human comments are surfaced for a decision, never silently acted on.

**This skill edits no source file and commits nothing.** It polls, triages,
pushes, and talks to GitHub. Editing is `/review:fix`'s job.

## Core principles

1. **Baseline, then diff.** Snapshot the PR once at start. On every later tick,
   act only on what is *new or still-open* versus that baseline — never re-litigate a
   comment already handled or a check already green. (Learned the hard way:
   without a baseline the monitor churns on stale findings.)
2. **One monitor per PR.** Before starting, check for an existing tracker for this PR.
   If one is active, resume it — do **not** spin up a second loop. Two monitors on one
   PR means double subagents, double commits, confusion.
3. **The ledger is the source of truth; the tracker is a mirror.** Finding state
   lives in `~/.claude/review-findings/<owner>__<repo>/pr-<n>.json`, outside the
   repository and shared with `/review:fix`. The tracker is the human-readable view
   of it, carrying the same ledger IDs. When they disagree, the ledger is right.
4. **Fix what's yours; ask about the rest.** CI failures and the bot's own unresolved
   review threads are auto-fixed. Human review comments and nit/suggestion-level items
   are logged and reported for the user to decide — pause and ask before acting.
5. **Delegate the fixing.** Parallelism, partitioning, and the agent contract belong
   to `/review:fix`, which owns one lock per ledger and one commit per finding. This
   skill groups nothing, dispatches nothing, and edits nothing. Append the finding,
   call the skill, read the result back.
6. **Respect the permission deny-list** in `shared/fix-contract.md`, which is the
   single copy both skills work from. Never `gh pr merge`, never force-push, never
   `git reset --hard`, never touch the default branch. Fixes are pushed to the *PR
   branch*. Merging stays with the user; surface the command, don't run it.
   The one line that differs between the two callers: **`/review:fix` pushes when
   invoked directly, but not here — the push is this skill's job.** Phase 2 passes
   `--no-push` for exactly that reason, and nothing it committed reaches GitHub
   until Phase 3 runs. Dropping that flag would hand the push to the fixer
   mid-tick, before this skill has reconciled the tracker.

## Inputs

```
/monitor-pr <pr-number> [--repo owner/name] [--auto | --critical-only]
```

- `<pr-number>` — required. `--repo` defaults to current repo (`gh repo view`).
- Default mode: auto-fix **CI failures** + **unresolved bot review threads**; **gate**
  human comments and suggestions (log + report + ask).
- `--auto` — also act on human comments and suggestions without pausing.
- `--critical-only` — act only on CI failures and blocking bot threads; ignore nits.

Work happens in the PR's worktree/checkout. If the session isn't already there, check
out the PR branch first (`gh pr checkout <n>`); prefer running under a worktree from
`start-session`.

## Running the commands

Each command below is one simple command with literal arguments. Run it as
written, one per Bash call, with every `<PLACEHOLDER>` replaced by its literal
value. Do not add `;`, `&&`, `|`, `>`, `<`, `$(…)`, shell variables or
heredocs, and do not wrap a command in another to save a call. A Claude Code
session isolated in a worktree refuses any Bash call it cannot prove stays in
the worktree, and the monitor must run there too. Single-quote a value that
contains spaces or shell metacharacters. A reply or comment body goes in a file
under `<SCRATCH_DIR>`, written with the Write tool.

| Placeholder | Value | Where it comes from |
|---|---|---|
| `<PLUGIN_ROOT>` | this plugin's directory | the ledger setup below |
| `<PR_NUMBER>`, `<PR_URL>`, `<REPO>`, `<OWNER>`, `<NAME>` | the PR and its repository | init's `pr_number=`, `pr_url=`, `repo=`, `owner=`, `name=` lines |
| `<LEDGER>`, `<RUN_ID>`, `<SCRATCH_DIR>` | the ledger, this tick's run id, a private dir for snapshot and message files | init's `ledger=`, `run_id=`, `scratch_dir=` lines |
| `<ID>`, `<THREAD_ID>`, `<AUTHOR>`, `<SHA>` | a finding, and its thread, author and fix | the ledger |
| `<CHECK_NAME>` | a failing check's `name` | the poll snapshot |

Run Python as `python3 -I`: the working directory is the PR's checkout, and
`-I` keeps a module planted there from loading.

## The ledger and the tracker

### The ledger — where state lives

The same file `/review:review` writes and `/review:fix` consumes. Resolve its path
with the plugin script rather than composing it by hand.

`<PLUGIN_ROOT>` is the parent-of-parent of the base directory Claude Code named
when it loaded this skill: that directory ends in `skills/monitor-pr`, so drop
those two components. Write the result out as an absolute path, without `..`.
If `<PLUGIN_ROOT>/scripts/findings_ledger.py` is not there, Glob for
`review/scripts/findings_ledger.py` under `~/.claude/plugins` only. Never search
the working directory: it is the **reviewed repository**, not this plugin, so a
bare `scripts/poll-pr.sh` finds nothing — or worse, finds a same-named script in
the repo under review.

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py init --for monitor --pr <PR_NUMBER>
```

With `--repo owner/name`, add `--repo owner/name`. It prints one `key=value` per
line — `pr_number`, `pr_url`, `repo`, `owner`, `name`, `head_branch`,
`cross_repo`, `ledger`, `ledger_exists`, `run_id` and `scratch_dir` — and exits 1
with an `error:` line if `gh` cannot find the PR. Run it at the start of every
tick: it is one `gh` call, and the run id names the tick. `scratch_dir` is the
same directory on every tick of one PR.

The ledger holds each finding's status, its `external_ref` (the check or thread it came
from), and its `resolved_by_sha` once fixed. It sits outside the repository, so it
survives compaction, `git clean`, and a worktree switch — and it is what lets the
monitor and the fixer agree on what is already done.

### The tracker — the human-readable mirror

Path: `.claude/pr-monitor/pr-<n>.md` (create the dir if needed). It exists so a
person can read the monitor's state at a glance. It is **not** the store: every row
carries the ledger ID it mirrors, and a disagreement is settled by re-reading the
ledger, never by editing the tracker to match a memory.

```markdown
# PR #<n> monitor — <owner/name>
branch: <head-branch> · mode: <default|auto|critical-only>
ledger: ~/.claude/review-findings/<owner>__<repo>/pr-<n>.json
baseline @ <first-poll>: checks=<pass/fail/pending> · threads bot=<n> human=<n> · reviewDecision=<...>
last poll: <ts> · last summary: <one line>

## Open
- [ ] F003 · ci · critical · check="build (rust)" · with review:fix
- [ ] F004 · review-bot · critical · thread=PRRT_x · src.rs:88 · with review:fix
- [ ] F005 · review-human · needs-decision · thread=PRRT_y · api.ts:12 · REPORTED, awaiting user
- [ ] F006 · review-bot · deferred by fix · decision: outbox table, CDC, or accept the window?

## Done
- [x] F001 · ci · check="lint" · <sha> · pushed @ <ts>
- [x] F002 · review-bot · thread=PRRT_z · <sha> · pushed, thread resolved @ <ts>
```

Rows carry no `owner=agent:…` — this skill owns no agents. A finding in flight is
"with review:fix", and its authoritative status is the ledger's.

Refresh it from `python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py show --ledger <LEDGER>`
after each phase. **Delete it when Open is empty
and CI is green** — that is the signal the monitor's job is complete. The ledger
stays: it is the record of what was fixed, what was deferred, and why.

## Triage matrix

| Signal (from `poll-pr.sh`) | Default | `--auto` | `--critical-only` |
|---|---|---|---|
| CI check `failing` | fix | fix | fix |
| Bot thread, unresolved, blocking/critical | fix + resolve | fix + resolve | fix + resolve |
| Bot thread, nit/suggestion | report + ask | fix + resolve | ignore |
| Human review thread / requested change | report + ask | fix | report + ask |
| Human issue comment | report + ask | fix | report + ask |
| `pending` checks | wait (tighten interval) | wait | wait |
| all green, no open threads | converge → cleanup | converge | converge |

**fix** here means *append to the ledger and let `/review:fix` do it* — this skill
never edits. **report + ask** means the finding is not appended at all; it stays out
of the ledger until the user says otherwise. **ignore** appends nothing and asks
nothing.

"Blocking/critical" vs "nit": judge from the comment body and any `reviewDecision:
CHANGES_REQUESTED`. When unsure, treat a bot thread as fixable and a human thread as
needs-decision. Every **fix** in this table implies the Phase 3 acknowledgement — once
the fix is pushed, resolve the corresponding thread, or reply @author if it isn't
resolvable. This applies to human comments too, whenever their fix actually ships.

## Workflow

### Phase 0 — Start / resume (once)

1. Run the ledger setup `init` above.
2. If `.claude/pr-monitor/pr-<n>.md` exists → **resume**: read it, then reconcile
   against the ledger, which is authoritative. Skip re-baselining.

   ```bash
   python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py show --ledger <LEDGER> --json
   ```

   Otherwise take the Phase 1 snapshot, write the baseline block, and append
   every currently-failing check and unresolved actionable thread to the ledger
   as in Phase 2.
3. **Check whether a ledger exists** — init's `ledger_exists=` line.
   `/review:review` writes it; a PR that was never reviewed has none, and Phase 2
   will create one with `--create`. A created
   ledger has an **empty `context` block**; `/review:fix` discovers the test setup
   on its first run and records it there. Suggest `/review:review <pr-url>` first
   when the PR has not been reviewed, so its findings are in the ledger before the
   monitor starts.
4. Announce the monitor is live and the cadence, then begin the loop.

### Phase 1 — Poll (each tick)

Run init (it names this tick's `<RUN_ID>`), then the read-only snapshot:

```bash
<PLUGIN_ROOT>/skills/monitor-pr/scripts/poll-pr.sh <PR_NUMBER> --repo <REPO> --out <SCRATCH_DIR>/poll.json
```

It prints the snapshot as JSON — `checks` (`failing`, `pending`, `passing`),
`threads` (`bot`, `human`), `issue_comments`, `reviewDecision`,
`mergeStateStatus` — and writes the same JSON to `poll.json` for Phase 2. A
failing GitHub Actions check carries `classification`, the classified failed-step
log, when its log could be read.

Diff against the ledger. New failing checks and newly-unresolved threads become
findings to append in Phase 2; checks that went green and threads now
resolved/outdated move to `Done` in the tracker. Merged/closed PR → stop and clean up.

A finding already in the ledger as `deferred` is **not** new, however the poll looks
— `/review:fix` decided a human has to answer it. Leave it where it is.

### Phase 2 — Hand the findings to `/review:fix`

This skill writes no file in the repository and makes no commit. It converts what
the poll found into ledger entries and calls the fixer.

**1. Append each new actionable finding**, with the `external_ref` that is its
return path to GitHub. Dedupe is the ledger's job — an unresolved thread re-polled
every tick appends once.

A failing CI check, selected by name from the snapshot. Its payload is the
check's `classification` (from `scripts/review_formatter.py`'s
`classify_ci_failure`), or a generic "CI check failed" finding when the log
could not be classified:

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py append --ledger <LEDGER> --source ci --from <SCRATCH_DIR>/poll.json --check '<CHECK_NAME>' --create --pr-url <PR_URL>
```

An unresolved review thread, selected by its `id` from the snapshot's `threads`:

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py append --ledger <LEDGER> --source review-thread --from <SCRATCH_DIR>/poll.json --thread <THREAD_ID> --create --pr-url <PR_URL>
```

Repeat `--check` or `--thread` to append several in one command. An unknown name
or id exits non-zero and appends nothing. `--create` is a no-op once the ledger
exists, so both commands are safe every tick.

**Gated findings are never appended.** A human comment or a nit in default mode
stays out of the ledger entirely — appending it would hand `/review:fix` work the
user has not approved. Mark it `needs-decision` in the tracker, report it, and ask.
Only after the user agrees does it get appended.

Transient CI failures — a timeout, a network blip — classify as `info` and the
normalizer drops them. Nothing to fix; the next poll re-runs them.

**2. Call the fixer.**

```
Skill review:fix <n> --no-push
```

It takes the ledger lock, routes every `open` finding to a strategy, applies it,
makes one commit per finding, and runs the suite once per partition — iterating
until the branch is green before it returns. **`--no-push` is required, not
decorative:** invoked without it the fixer pushes its own green branch and
acknowledges its own threads, which would double up with Phase 3.

Do not pass a finding list. Selection is `status == "open"`, which is exactly the
set just appended plus anything an earlier tick could not finish.

**3. Read the result back.**

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py show --ledger <LEDGER> --status committed,deferred --json
```

Each `committed` finding carries `resolved_by_sha`; each `deferred` one carries
`deferral.decision_needed`. Mirror both into the tracker. A deferred finding is a
question for the user, not a retry — re-appending it next tick would loop forever.

If `/review:fix` pauses on a finding it could not get to green, it surfaces that
as a question. Pass it through to the user unchanged; do not re-run the fixer over
it and do not push a partial result past it.

### Phase 3 — Push, then close the loop

`/review:fix` left its commits on the local head branch. Nothing has reached GitHub
yet, so CI has not re-run and no thread can honestly be resolved.

0. **Push the head branch.**

   ```bash
   git push origin HEAD
   ```

   Run it from the PR's worktree, which is the session's working directory.

   Never `--force`, never `--force-with-lease`, never a refspec naming the default
   branch. A rejected push means the remote moved: pull with rebase off, inspect,
   and report — do not resolve any thread, because the fix is not on the PR.

   Push once per tick, after the fixer returns, not once per commit. Each push
   triggers CI.

1. Mark every finding the push carried `pushed` in the tracker, against its sha.
2. **Always acknowledge the comment that prompted the work** — non-negotiable once the
   fix is on the PR branch, for **bot and human** comments alike. The handle is in
   the finding's `external_ref` (`thread_id`, `comment_id`, `author`), which is why
   it is recorded at append time and survives the round trip through the fixer.

   **Skip any finding that already carries an `acknowledged` entry for that
   thread.** `/review:fix` can also reply and resolve — for work that was already
   pushed when it ran, or when a user invoked it directly with `--ack-only` — and
   the ledger is what keeps one reviewer from being answered twice. Record each
   acknowledgement the same way:

   ```bash
   python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py ack --ledger <LEDGER> --id <ID> --thread <THREAD_ID> --action reply+resolve --run <RUN_ID>
   ```

   Use the `--action` that matches what was done: `resolve`, `reply`, or
   `reply+resolve`.

   A **deferred** finding gets a reply stating the decision it needs, and the
   thread stays **open**. Resolving it would hide the one finding that most needs
   a human.
   - **Inline / resolvable review thread** → resolve it. It prints
     `resolved=true` or `resolved=false`:
     ```bash
     python3 -I <PLUGIN_ROOT>/scripts/pr_threads.py resolve --thread <THREAD_ID>
     ```
   - **Not inline / not resolvable** (a PR-level issue comment, or any comment with no
     resolve handle) → reply with a **new comment that @-mentions the original author**
     and points at the fix. Write the body — `@<AUTHOR> addressed in <SHA> — <one
     line of what changed>.` — to `<SCRATCH_DIR>/comment-<ID>.md` with the Write
     tool, then:
     ```bash
     gh pr comment <PR_NUMBER> --repo <REPO> --body-file <SCRATCH_DIR>/comment-<ID>.md
     ```
     To reply *inside* an existing review thread instead of at PR level, write the
     same body to `<SCRATCH_DIR>/reply-<ID>.md` and post it to the thread. It
     prints `url=` and `resolved=` lines; add `--resolve` to resolve the thread in
     the same command:
     ```bash
     python3 -I <PLUGIN_ROOT>/scripts/pr_threads.py reply --thread <THREAD_ID> --body-file <SCRATCH_DIR>/reply-<ID>.md
     ```
3. Let CI re-run; the next poll confirms green or surfaces a follow-up failure.

### Phase 4 — Converge and clean up

When `Open` is empty **and** CI is green **and** no unresolved actionable threads
remain:

- Post/keep a short summary: what was fixed, what was pushed, what still needs the user
  (gated items, deferrals from `/review:fix`, merge).
- **Delete the tracker**. **Keep the ledger** — it records what was fixed and
  what was deferred, and a reopened PR resumes from it.

  ```bash
  rm .claude/pr-monitor/pr-<PR_NUMBER>.md
  ```
- Release the fixer's lock if a killed run left one:

  ```bash
  python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py unlock --ledger <LEDGER>
  ```
- Stop scheduling further ticks. If `mergeStateStatus` is `BLOCKED` only on approval,
  say so — do not attempt the merge.

## Cadence — drive with `/loop`

Built to run as a loop. Drive it with the **`/loop`** skill: each firing
re-enters and runs one Phase 1→3 tick. Under the hood that uses `ScheduleWakeup` for
dynamic pacing — if you aren't launched via `/loop`, self-schedule the next tick with
`ScheduleWakeup`.

Pick the interval by what you're waiting on (align to the prompt-cache window):

- **CI running / fixes in flight** → ~**240s** (checks resolve in minutes; stays cache-warm).
- **Idle, awaiting human review** → ~**1200–1800s** (nothing changes minute-to-minute).
- Stop the loop entirely at Phase 4, or if the PR is merged/closed.

Always pass the same `/monitor-pr <n>` prompt back so the next firing repeats the tick.

## Gotchas

- **No `Agent` in `allowed-tools`, deliberately.** Dispatch belongs to `/review:fix`,
  which pins `subagent_type` *and* `model` per strategy. An agent launched from here
  would inherit the session model and commit from a second `.git/index`.
- **Deferred tools.** `ScheduleWakeup` is native. If you track in-flight work with
  `TaskCreate`/`TaskUpdate`, the **ledger** stays the source of truth (it survives
  compaction; task state may not).
- **`poll-pr.sh` mutates nothing on GitHub.** It only reads; `--out` writes the local snapshot file. Appending, pushing, and thread
  resolution are your job, per the matrix; editing and committing are not.
- **Bot detection.** The script flags authors containing `claude-code-action` or ending
  `[bot]` as bots. If this repo's Claude reviewer uses a different login, pass it via
  `--bot <substring>` to `poll-pr.sh`.
- **Don't append outdated threads.** `isOutdated: true` usually means the code moved
  on; verify before spending a fix run on it.
- **The fixer needs a clean tree**, and hard-stops on edits it cannot attribute to
  a ledger finding. It exempts `.claude/pr-monitor/pr-*.md` for exactly this
  reason — the tracker is dirty on every delegated run. Anything *else* left
  uncommitted will stop the fixer and surface as a question.
- **Suggestion rounds.** A poll surfacing only nits/human comments in default mode is
  a *report*, not a work order — summarize and wait for the user.
- **One PR, one tracker, one loop.** Re-invoking on a PR that already has a tracker
  resumes it; it never starts a parallel monitor.
