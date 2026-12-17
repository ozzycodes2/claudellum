---
name: fix
description: Apply and commit fixes for the findings a prior /review:review recorded — refactor code smells using the named Fowler/Kerievsky refactoring in the language's own idiom, rewrite flagged documentation and comments for clarity, regenerate stale generated artifacts, and defer anything needing a human design decision rather than guessing. Then push the head branch once the suite is green and answer the review comments that raised them: reply with the fix and resolve the thread. Use after /review:review when you want the findings actually resolved on the PR, one commit per finding. Edits files, commits, pushes the PR branch, replies and resolves; never force-pushes, never merges. Also the fix engine behind monitor-pr.
allowed-tools: Bash Read Write Edit Grep Glob Skill Task Agent
disable-model-invocation: false
---

# Fix Review Findings

`/review:review` names the refactoring that resolves each finding and then posts
it as a comment. This skill is the consumer that `required_actions` was written
for: it reads the durable findings ledger, applies each fix, commits one finding
at a time, and answers the comment that asked.

It **edits, commits, pushes the PR's head branch once the suite is green, then
replies and resolves.** The push is what makes acknowledgement honest: a thread
is resolved only when its commit is visible on the remote (Step 7.1), so the run
that pushes is the run that can close the loop.

Under `monitor-pr` the push stays with the caller, which passes `--no-push`.

## Inputs

```
/review:fix [<pr-number|pr-url>] [--repo owner/name]
            [--dry-run]            plan and partition only; write nothing
            [--max-concurrent N]   parallel agents, default 4
            [--force]              break a stale ledger lock
            [--ack-only]           skip Steps 1–6.5; only answer review comments
                                   for findings whose commits are already pushed
            [--no-ack]             fix, commit, and push; reply to and resolve
                                   nothing
            [--post-deferred]      post one PR comment for deferrals that have
                                   no thread to reply to (off by default)
            [--no-push]            commit only; leave the branch ahead of origin
                                   (what monitor-pr passes — it owns the push)
```

With no argument, Step 0 uses the current branch's PR. There is no `--only` or
`--severity` flag: the scope is every open finding. Selection is
`status == "open"`, which also lets `monitor-pr` process just the findings
appended since its last tick.

## Running the commands

Each command below is one simple command with literal arguments. Run it as
written, one per Bash call, with every `<PLACEHOLDER>` replaced by its literal
value. Do not add `;`, `&&`, `|`, `>`, `<`, `$(…)`, shell variables or
heredocs, and do not wrap a command in another to save a call. A Claude Code
session isolated in a worktree refuses any Bash call it cannot prove stays in
the worktree, and this skill must run there too. Single-quote a value that
contains spaces or shell metacharacters.

Text with more than one line — a commit message, a reply — goes in a file under
`<SCRATCH_DIR>`, written with the Write tool, and the command names the file.
`<SCRATCH_DIR>` is outside the repository, so those files never dirty the tree.

| Placeholder | Value | Where it comes from |
|---|---|---|
| `<PLUGIN_ROOT>` | this plugin's directory | Step 0 |
| `<PR>` | the PR number or URL this skill was invoked with | the invocation |
| `<PR_NUMBER>`, `<PR_URL>` | the PR | init's `pr_number=`, `pr_url=` lines |
| `<HEAD_BRANCH>`, `<CROSS_REPO>` | the PR's head branch; whether it comes from a fork | init's `head_branch=`, `cross_repo=` lines |
| `<LEDGER>` | the findings ledger | init's `ledger=` line |
| `<RUN_ID>` | this run's id | init's `run_id=` line |
| `<SCRATCH_DIR>` | a private dir for message files | init's `scratch_dir=` line |
| `<ID>` | a finding id, e.g. `F003` | the ledger |
| `<SHA>` | a commit | `git rev-parse HEAD` after the commit |
| `<THREAD_ID>`, `<REPLY_URL>` | a review thread; the reply posted in it | Step 7.2's `matched`; `reply`'s `url=` line |

Run Python as `python3 -I`: the working directory is the PR's checkout, and
`-I` keeps a module planted there from loading.

## Step 0: Resolve the ledger

`<PLUGIN_ROOT>` is the parent-of-parent of the base directory Claude Code named
when it loaded this skill: that directory ends in `skills/fix`, so drop those
two components. Write the result out as an absolute path, without `..`. If
`<PLUGIN_ROOT>/scripts/findings_ledger.py` is not there, Glob for
`review/scripts/findings_ledger.py` under `~/.claude/plugins` only and use that
plugin's directory. Never search the working directory: the repo under review
could plant a script there.

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py init --for fix --pr <PR>
```

With no PR argument, drop `--pr <PR>` and `init` asks `gh` for the current
branch's PR. With `--repo owner/name`, add `--repo owner/name`. It prints one
`key=value` per line:

```text
pr_number=123
pr_url=https://github.com/acme/widgets/pull/123
repo=acme/widgets
owner=acme
name=widgets
head_branch=feat-retry
cross_repo=false
ledger=/Users/me/.claude/review-findings/acme__widgets/pr-123.json
ledger_exists=true
run_id=fix-20261217T120000Z-4242
scratch_dir=/var/folders/xy/T/review-acme__widgets-pr-123
```

Keep these lines: every later step quotes them. If `init` exits 1, report its
`error:` line and stop.

If `ledger_exists=false`:

> No findings ledger for PR #\<N>. Run `/review:review <url>` first.

**Do not reconstruct one by scraping the posted review.** The inline-comment
round-trip loses `remedy`, `refactoring`, `drift_class`, and `code_says` — which
are exactly the fields that select a strategy.

## Step 1: Lock, reconcile, and establish green

### 1.1 Take the lock

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py lock --ledger <LEDGER> --run <RUN_ID>
```

Add `--force` only when the user passed `--force`, to break a stale lock.

One `fix` run per ledger, for the same reason `monitor-pr` allows one monitor per
PR: two runs on one branch means double commits and interleaved edits. A lock
older than two hours is stale — report it and offer `--force`.

### 1.2 Reconcile against git, not against the ledger

The ledger records what a previous run *believed*. Verify it:

- For each `committed` finding, run `git cat-file -e '<SHA>^{commit}'`; exit 0
  means the commit exists. A sha that no longer exists (branch reset, worktree
  swap) demotes the finding to `open`.
- For each `claimed` or `applied` finding, check
  `git status --porcelain --untracked-files=all` for its recorded files — a
  previous run died mid-flight.
- **Hard stop if the tree is dirty with edits `fix` cannot attribute** to a
  finding in the ledger. Report the paths and ask. Never `git stash`, never
  `git restore` a path you did not write.
  - One exemption: `.claude/pr-monitor/pr-*.md`. That is `monitor-pr`'s tracker,
    written by the caller that just invoked this skill, so it is dirty on every
    delegated run. Leave it alone and never stage it — a monitor's scratch file
    has no business in a fix commit.
- For attributable in-flight edits, show the diff and ask: commit as-is, or
  discard and redo that finding.

### 1.3 Check the ledger is not stale

Compare `pr.head_sha` against current `HEAD`. If the branch has moved since the
review, **every `line` in the ledger is suspect.** Warn, and treat agent rule 5
(locate by content, not by line) as mandatory rather than advisory.

### 1.4 Establish a green baseline

If `context.test_setup` is absent — a ledger `/review:review` wrote carries none,
and neither does one `monitor-pr` created with `--create` — derive it from the
repo about to be edited. Read the task runner first (`justfile`, `Makefile`,
`package.json` scripts, `Cargo.toml`, `pyproject.toml`), then the CI workflow
steps, and settle:

- `test_command`, `can_run_safely`, `safety_notes`
- `build_system.commands`: `test`, `lint`, and the build or regeneration recipes

`can_run_safely` is false when the suite needs services, credentials, or network
it cannot confirm locally; say which in `safety_notes`. Record it so later runs
and `monitor-pr` ticks reuse it:

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py set-context --ledger <LEDGER> --json '{"test_setup": {"test_command": "<cmd>", "can_run_safely": true, "safety_notes": "<why not, if false>"}, "build_system": {"commands": {"test": "<cmd>", "lint": "<cmd>"}}}'
```

Keep the JSON on that one line. When a value contains a single quote, write the
same JSON with the Write tool to `<SCRATCH_DIR>/context.json` and pass
`--json-file <SCRATCH_DIR>/context.json` in place of `--json '…'`.

`set-context` replaces each top-level key it is given. A ledger may already hold
a `build_system` with `type`, `files`, or `install`, so read `context.build_system`
first and merge the discovered `commands` into it before recording.

Then continue to the baseline:

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py run --ledger <LEDGER> --name test
```

`run` executes `context.test_setup.test_command` in the working directory and
exits with its status, so a compound command such as `cd api && make test`
works even though this session could not run it directly. It exits 3 without
running anything when `can_run_safely` is not true, and 2 when no command is
recorded. Set the Bash tool's `timeout` to cover the suite, up to `600000`.

**You cannot refactor on red.** If the baseline fails, nothing afterwards can
distinguish breakage this run caused from breakage it inherited. On a red
baseline, stop and report — unless the user asks to fix the baseline first, which
is its own finding.

Where `can_run_safely` is false there is no baseline and no iteration loop; see
`shared/fix-contract.md`.

## Step 2: Route every open finding

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py show --ledger <LEDGER> --status open --json
```

Read `references/strategy-routing.md` and assign each finding exactly one
strategy: **S0** formatter, **S1** refactor, **S2** repair, **S3** prose, **S4**
comment, **S5** regenerate, **S6** defer. First match wins.

Every finding gets a strategy. Nothing is dropped. S6 is the honest-deferral
path, not a filter — if most findings land there, the routing is too lax and the
report must make that visible.

### Findings with no `path`

Common and deliberate: architectural findings and CI-ingested findings carry no
location. Do not guess a file and do not drop the finding.

1. If the `body` or `remedy` names a symbol, `rg` for it and derive the file set.
2. Confirm the symptom at the candidate before editing.
3. Zero candidates, or more than three → **S6** `ambiguous-remedy`.

**Never dispatch an agent with neither a file anchor nor a symbol.** That is how
this skill would rewrite half the repository.

## Step 3: Order the work

Per `references/strategy-routing.md`:

1. **S5 first** for any path S1/S3/S4 also touch — regeneration overwrites hand
   edits.
2. **S2** — correctness and security.
3. **S3, S4, S0.**
4. **S1 last** — where the suite could not run these are unverified, and at the
   tip of the branch an unwind is one `git revert`.
5. Within a sequential group, **descending line number.**

## Step 4: Dispatch

Partition open findings by **file set**. A rename's file set is every file that
references the symbol — find them with LSP `findReferences`, or `rg -w`, before
partitioning, because the rename tool rewrites all of them. Disjoint sets get one agent each, all
dispatched in a single message. Findings sharing any file collapse into one
agent that handles them sequentially, re-reading the file between findings. Cap
concurrency at `--max-concurrent` (default 4).

**Agents edit; this skill commits and verifies.** There is one `.git/index` per
worktree, so concurrent commits from several agents interleave and a commit ends
up carrying another agent's half-finished work; and a test suite with shared
fixtures — a database it resets, a port it binds — corrupts the run when four
agents start it at once. The agent prompts forbid every `.git`-writing command
and every suite invocation; the orchestrator stages the reported paths and runs
the suite itself.

The partition is therefore both the concurrency unit and the verification unit.

Pin **both** `subagent_type` and `model` on every dispatch — an omitted `model`
inherits the session model and collapses the intended split:

| Strategy | `subagent_type` | `model` |
|---|---|---|
| S1 design-level | `general-purpose` | `opus` |
| S1 mechanical | `general-purpose` | `sonnet` |
| S2 | `general-purpose` | `opus` |
| S3, S4 | `general-purpose` | `haiku` |

Use the verbatim prompts in `references/subagent-prompts.md`, with the catalog
row, the idiom rows, the tool rows, and the rules **inlined** — a subagent runs
in the reviewed repo and cannot resolve a path inside this skill.

### Deterministic first

Read `references/refactoring-tools.md`. A move a tool covers is applied by the
tool, not rewritten by a model: the prompt carries the tool row, and the agent
reports the command in `tool_applied`. A tool the table marks
orchestrator-only — it rewrites the whole project — you run yourself, like
S0, before dispatching the partition it touches, and commit it as that
finding.

S0, S5, and S6 need no agent: run the formatter, run the regeneration recipe, or
record the deferral.

### S5 — resolve the regeneration command

In order: a command named literally in `remedy`; an entry in
`context.build_system.commands`; a task-runner recipe whose name matches the
artifact. None resolves → **S6** `no-regen-command`. Commit only the generator's
output, and prove idempotence by running it twice (`git diff --exit-code` clean).

Run a recipe recorded in `context.build_system.commands` as
`python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py run --ledger <LEDGER> --name <recipe>`.
A command from `remedy` or the task runner that is one simple command runs as
written; a compound one is recorded under `build_system.commands` with
`set-context` first, merged as in Step 1.4, and then run by name.

### S0 — run the repo's formatter, not a reported diff

A formatting finding may arrive with a diff attached — from a linter the security
scan ran, or from a CI job `monitor-pr` ingested. Treat it as evidence that drift
exists, discard the diff, and run `context.build_system.commands.lint` autofix:
the tool is authoritative and a review-time diff is stale by now. One batch
commit. No lint command → **S6** `no-lint-command`.

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py run --ledger <LEDGER> --name lint
```

That runs the recorded `lint` command as is. When it only checks, run the
linter's fix mode instead, as one simple command, or record it under
`build_system.commands` and run it by name.

## Step 5: Commit per finding, verify per partition

Agents never run the suite. As each agent reports `applied`, commit its finding
as reported. After a partition's last commit, run the suite once, as in Step
1.4:

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py run --ledger <LEDGER> --name test
```

Verifying per finding costs one suite run per finding; verifying per partition
costs one per partition. On a suite that takes minutes — which is most of them —
that difference is the dominant term in how long a fix round takes, and the
information it buys is recoverable: a red partition is a handful of commits, and
`git bisect` finds the guilty one in a couple of runs.

**When the partition goes red:**

1. `git bisect` across the partition's commits, using the suite as the test.
   One command per call: `git bisect start <BAD_SHA> <GOOD_SHA>`, where good is
   the commit before the partition's first, then
   `git bisect run python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py run --ledger <LEDGER> --name test`,
   then `git bisect reset` once it names the first bad commit.
2. Re-dispatch that finding with the failure output attached. Adjust the change,
   never the test's expectations unless the finding is about the test.
   **Do not revert. Do not commit a WIP. Do not defer.**
3. Re-run the suite. Repeat until green.

**Never leave the branch red.** The claim each commit makes — that the branch is
green at that commit — is written at commit time and made true at partition
time. A fix round that ends red has not ended.

**When the loop stalls**, escalate rather than abandon: if the failure output
stops changing, re-dispatch on a stronger model with the full failure history. If
that also stalls, **surface the finding to the user as a live question and pause
on it.** Never silently defer it and never move on as though it were handled.

No runnable suite (`context.test_setup.can_run_safely` is false) → commit as
reported and say so in the Step 8 report; CI is the verification.

Commit per `shared/fix-contract.md` — headline, body, preservation line, trailer.
Write the whole message with the Write tool to `<SCRATCH_DIR>/commit-<ID>.txt`,
stage exactly the paths the agent reported, and commit from the file:

```bash
git add -- <path> <path>
```

```bash
git commit -F <SCRATCH_DIR>/commit-<ID>.txt
```

Then read the new commit's sha and record it:

```bash
git rev-parse HEAD
```

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py resolve --ledger <LEDGER> --id <ID> --sha <SHA> --strategy S1
```

## Step 6: Record deferrals

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py defer --ledger <LEDGER> --id <ID> --reason <reason> --decision '<the one-sentence question a human must answer>' --run <RUN_ID>
```

A deferred finding gets **no edit and no commit**, keeps its original severity,
and never gets a bare `TODO` as a consolation prize. This skill does not file
tickets.

## Step 6.5: Push the head branch

Every commit from Step 5 sits on a branch that is green and verified. Push it —
that is what lets Step 7 resolve the threads in this same run instead of handing
the user a second command.

Skip entirely under `--no-push`, `--dry-run`, or `--ack-only`, and skip when
Step 5 made no commits.

### 6.5.1 Gate on green

Push only when **all** of these hold:

- Every partition's final suite run passed. A partition still red, or a finding
  Step 5 paused on, blocks the push for the whole run — do not push "the green
  part". The branch tip is what CI and reviewers see.
- No finding is in `claimed` or `applied` state. Everything is `committed` or
  `deferred`.
- The tree is clean: `git status --porcelain` is empty apart from the
  `.claude/pr-monitor/pr-*.md` exemption from Step 1.2.

The first is yours to judge. `push-gate` in 6.5.2 checks the other two.

Deferrals do **not** block the push. A deferral produced no commit, so the
pushed branch is exactly the verified work.

Where `context.test_setup.can_run_safely` is false there is no local green
signal and CI is the verification — push, and mark every commit `Unverified` in
the Step 8 report. Withholding the push there withholds the only signal
available.

### 6.5.2 Push

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py push-gate --ledger <LEDGER> --head-branch <HEAD_BRANCH> --cross-repo <CROSS_REPO>
```

`push-gate` checks that `HEAD` is the PR's head branch, that the PR is not from
a fork, that the tree is clean apart from the tracker, and that no finding is
still `claimed` or `applied`. It prints `push=ok` and exits 0, or prints
`push=refused` with one `reason=` line per failed check and exits 1. Only on
`push=ok`:

```bash
git push origin HEAD:refs/heads/<HEAD_BRANCH>
```

Checked out somewhere other than the PR's head branch, or the PR comes from a
fork whose head repo is not `origin` → **do not push.** Report it and let Step 7
fall back to acknowledging nothing. Guessing a remote pushes someone's work to
the wrong place.

**A rejected push is reported, never forced around.** `non-fast-forward` means
the remote moved while this run was working. Do not force-push, do not rebase,
do not pull — all three are on the deny-list and all three can discard a
collaborator's commit. Say the branch diverged, name the commits that stayed
local, and stop; the user re-runs after reconciling.

Push once, after the last partition. Pushing per commit re-triggers CI on every
one of them, which costs a full pipeline per finding and leaves a trail of runs
nobody reads.

## Step 7: Answer the review comments

`/review:review` asked each of these questions as an inline comment. A finding
resolved in silence leaves the reviewer with an open thread and no idea it was
handled, so close the loop: reply to the comment that raised it, and resolve the
thread when the work is actually on the PR.

### 7.1 Only acknowledge what the PR can show

```bash
git fetch origin <HEAD_BRANCH> --quiet
```

Then, once per committed finding, with its `resolved_by_sha`:

```bash
git merge-base --is-ancestor <SHA> origin/<HEAD_BRANCH>
```

Exit 0 means the commit is on the remote; exit 1 means it is not.

**A thread is resolved only when its commit is on the remote.** Run the check
even on a run that just pushed — it is what catches a partial push, a rejected
push, and a sha the ledger recorded from an earlier run that no longer exists.
Resolving a thread for a commit that exists only on this machine tells a
reviewer to go look at something they cannot see.

After a successful Step 6.5 the check passes for everything this run committed,
and the loop closes in one command. When Step 6.5 was skipped or refused, it
fails for those commits — that is the correct outcome, not a bug — and the work
finishes later:

```
/review:fix 123 --ack-only      # acknowledge pushed work only
```

Under `monitor-pr` this resolves itself — it passes `--no-push` and calls `fix`
before pushing, so nothing is acknowledged here, and `monitor-pr` acknowledges
in its Phase 3 after its push. One acknowledgement per thread, from whoever can
see the commit.

### 7.2 Map findings to threads

```bash
python3 -I <PLUGIN_ROOT>/scripts/pr_threads.py match --ledger <LEDGER> --pr-url <PR_URL> --json
```

`--pr-url` makes the script fetch the PR's review threads with `gh` itself. It
attributes a thread to `/review:review` by the Conventional Comments
marker its comments lead with (`**issue (blocking):** …`), so it works whichever
account posted the review. It pairs a thread with a finding on same-file plus
same-line or same-title, and returns `matched`, `ambiguous`,
`unmatched_findings`, `unmatched_threads`.

**Act only on `matched`.** An `ambiguous` entry means two findings fit one thread
equally well — report it and leave the thread alone. A wrong match answers a
reviewer's question with the resolution of a different question, which is worse
than leaving it open.

A `low` confidence match is still a match, but say so in the report so it can be
spot-checked. Findings with `reason: no-path` never had an inline comment — CI
failures and architectural findings — and are not a gap.

### 7.3 Reply, then resolve

Per `matched` entry, reply first. If the reply fails, do not resolve: a resolved
thread with no explanation is worse than an unresolved one.

Write the reply with the Write tool to `<SCRATCH_DIR>/reply-<ID>.md`, then post
it. For `action: reply+resolve`:

```bash
python3 -I <PLUGIN_ROOT>/scripts/pr_threads.py reply --thread <THREAD_ID> --body-file <SCRATCH_DIR>/reply-<ID>.md --resolve
```

For `action: reply`, the same command without `--resolve`.

It prints `url=<REPLY_URL>`, and with `--resolve` then `resolved=true`. The
script resolves only after the reply is posted: exit 1 with no `url=` line
means nothing was posted and nothing resolved; exit 1 after a `url=` line and
`resolved=false` means the reply landed but the thread is still open.

**Committed** — one line of what changed, and the sha:

> Fixed in `<sha>` — extracted the retry loop into `Transport::send_with_retry`
> so the backoff lives with the transport. `<test_command>` passes.

**Deferred** — the question, not an apology. The thread stays open:

> Not fixed — this needs a decision first: outbox table, CDC, or accept the
> window? Each changes the failure mode, so picking one here would be a guess.

Resolve for `action: reply+resolve` only. Never resolve a `reply` action. A deferral is the one finding that most needs a
human to see it, and resolving it hides it.

Write the reply from the diff and the finding, not from this run's shape. No
strategy codes, no finding IDs, no "as requested" — the reviewer is reading a PR,
not this skill's output. `F012` means nothing to them.

### 7.4 Record it

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py ack --ledger <LEDGER> --id <ID> --thread <THREAD_ID> --action reply+resolve --url <REPLY_URL> --run <RUN_ID>
```

Record `--action reply` for a reply that was not resolved, including a
`reply+resolve` whose resolve failed.

Idempotent per `(finding, thread)`, and the matcher skips anything already
recorded. That is what stops a re-run — or a `monitor-pr` tick after a manual
`fix` — from replying to the same reviewer twice.

`--no-ack` skips this whole step.

## Step 8: Report

```
Fix run complete — PR #<N>

Resolved (<n>):
  <sha>  refactor: move rate limiting into the transport   F003
  <sha>  docs: tighten the auth overview                   F007

Deferred (<n>):
  F012 · src/outbox.rs:88 · dual-write with no outbox —
         decision: outbox table, CDC, or accept the window?

Unverified (<n>):   # only when the suite could not run
  <sha>  F005 — suite not run (<safety_notes>); revert with `git revert <sha>`

Acknowledged (<n>):
  F003  replied + resolved   PRRT_x
  F012  replied, left open   PRRT_y   (deferred)

Not acknowledged (<n>):
  F009  ambiguous: PRRT_z fits F009 and F011 equally well
  F005  no inline comment to answer (CI finding)

Pushed <n> commit(s) to origin/<branch> (<sha>..<sha>). CI is re-running.
```

When Step 1.4 discovered the test setup, open the report with a line saying so
and what it recorded — `Test setup discovered and recorded: <test_command>
(can_run_safely: <bool>), lint: <lint command>` — so the user can correct a wrong
guess before the next run reuses it.

The last line states what reached the remote. When Step 6.5 was skipped or
refused, say which and name the command that finishes the job:

```
Not pushed — <reason: --no-push | suite red on partition 2 | branch diverged
from origin/<branch>>. <n> commit(s) on <branch>, ahead of origin.
Push, then `/review:fix <N> --ack-only`.
```

Then release the lock:

```bash
python3 -I <PLUGIN_ROOT>/scripts/findings_ledger.py unlock --ledger <LEDGER>
```

Make the deferral count prominent. A run that defers most of its findings has
mis-routed them, and that has to be visible rather than buried.

Make **Not acknowledged** equally prominent. An unanswered thread is a question
the reviewer is still waiting on. On a run that pushed, the only entries left
are genuine gaps — an ambiguous match, a finding with no inline comment — and
each needs a human. On a run that did not push, the whole list is one push away
from closing.

And `unlock` runs on every exit path, including a refused or rejected push. A
run that dies holding the lock blocks the next one for two hours.

`--post-deferred` posts one PR-level comment listing deferrals that had **no
thread to reply to**. Deferrals with a thread are answered in Step 7.3 instead,
where the reviewer who raised them is actually looking. Off by default. Write
the comment to `<SCRATCH_DIR>/deferred.md`, then:

```bash
gh pr comment <PR_NUMBER> --body-file <SCRATCH_DIR>/deferred.md
```

## Deny-list

From `shared/fix-contract.md`, which is the single copy: never `gh pr merge`,
never force-push, never touch the default branch, never `git reset --hard`,
never `git rebase`, never `--amend` a pushed commit, never `git stash`, never
`--no-verify`. A pre-commit hook rejection is a finding to report, not an
obstacle to route around.

The one permitted `git push` is Step 6.5's: fast-forward, to the PR's own head
branch on `origin`, from a green tree. Every other push — a different branch, a
fork remote, a force, a push to recover from a rejection — stays forbidden.

On GitHub, Step 7 is the whole permitted surface: reply in a review thread, and
resolve a thread whose commit is on the remote. Never resolve a thread this run
did not fix, never resolve a deferral, never dismiss a review, never edit or
delete someone else's comment, and never post a PR-level comment except the one
`--post-deferred` asks for.

One narrow exception, orchestrator-only: `git restore --source=HEAD -- <explicit
paths>` to discard a dead run's in-flight edits after the user confirms (Step
1.2), restricted to paths the ledger attributes to that finding.

## Notes

- Repo-agnostic by construction. Every command comes from the ledger's `context`
  block (`test_setup.test_command`, `build_system.commands.*`,
  `languages.primary`), discovered from the repo and recorded there when absent
  (Step 1.4); nothing about a toolchain, a ticket format, or a
  directory layout is hardcoded.
- Resumable. State lives in the ledger, outside the repository, so it survives
  compaction, `git clean`, and worktree switches.
- Idempotent. A second run with no new findings makes no commits, pushes
  nothing, replies to nobody twice, and says so.
- `monitor-pr` drives this skill for live CI failures and review threads; it
  keeps the polling and the push, and passes `--no-push` to say so.
  Acknowledgement belongs to whichever of the two can see the commit on the
  remote — under `monitor-pr` that is always `monitor-pr`, because `--no-push`
  leaves this skill's commits local.
