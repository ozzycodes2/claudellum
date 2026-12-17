# review

PR review by a Go pipeline, `review-pipeline`, that runs seven passes as
parallel headless Claude Code sessions: five lenses (contracts, logic,
reliability, security, tests), a conventions pass and a docs-drift pass. An Opus
coordinator reconciles their findings and a Sonnet judge rules on any the
coordinator dropped. The `review` skill captures the PR, drives the binary and
posts one unified GitHub review (summary + inline comments). Test execution and
coverage analysis are left to CI. See [pipeline/README.md](pipeline/README.md)
for the Go program.

## Usage

```
> review this PR: https://github.com/org/repo/pull/123
```

Or invoke the skill explicitly:

```
/review:review https://github.com/org/repo/pull/123
```

The review never auto-approves — the recommendation is always `COMMENT` or
`REQUEST_CHANGES`, keeping a human in the loop.

## Skills

| Skill | What it does |
|-------|--------------|
| `review` | Runs the pipeline and posts the unified review. Writes the findings ledger. |
| `docs-drift` | Detects docs drift (ADRs, OpenAPI, rendered artifacts, READMEs, comments) plus light DX fold (runbooks / caller migration) and completeness gaps. The pipeline's docs pass invokes it; it can also run standalone. |
| `fix` | Applies the recorded findings — refactors each smell by its named Fowler/Kerievsky move in the language's own idiom, rewrites flagged docs and comments, regenerates stale artifacts, defers design decisions. One commit per finding, then pushes the head branch once the suite is green and replies to and resolves the review comments that raised them; **never merges or force-pushes**. |
| `monitor-pr` | Continuously watches a PR (drive with `/loop`) for CI failures and new review comments, appends them to the findings ledger, delegates every edit to `fix`, pushes, and resolves/acknowledges each comment once its fix is pushed. |

Shared severity lives in `shared/severity-rubric.md`; the taxonomy source is
`shared/quality-review-pr-review-taxonomy.md`. Pass prompts and anti-patterns
are embedded in the binary (`pipeline/assets/`).

**Clean Code & design quality:** craft issues that hit correctness, invariants,
or maintainability are **blockers**, not deferred to nits — and not exempted by
module reach. Blast radius sets `critical` vs `high`, not blocking vs not. Each
finding names the refactoring that resolves it (Fowler, *Refactoring*;
Kerievsky, *Refactoring to Patterns*), using the language's idiom where it
diverges from the catalog's OO move.

**mac-ui tailoring:** `docs-drift` fetches mac-ui's **live** authority docs at
review time, since the framework changes, and checks the repo's docs against
them. It does this when the PR uses mac-ui: a `package.json` (root or workspace)
lists `@vlognow/mac-ui`, or the diff imports from it or references `mac-*`
elements. The docs come from `vlognow/mac-ui`; set `MAC_UI_REF_REPO`
(`owner/repo`), e.g. in the `env` block of `~/.claude/settings.json`, to use
another repo. Auditing source against mac-ui's violation catalog is not
covered.

## Fix the findings

`review` diagnoses; `fix` resolves. Every finding names the refactoring that
resolves it, and `fix` is the consumer that list was written for:

```
/review:fix 123
/review:fix https://github.com/org/repo/pull/123 --dry-run
```

It reads the findings ledger `review` wrote, routes each finding to one strategy —
refactor, repair, prose, comment, regenerate, formatter, or honest deferral — and
makes **one commit per finding** in the working tree. There is no `--only` and no
`--severity`: the scope is every open finding.

Then it answers the review. `review` raised each finding as an inline comment, so
`fix` replies to that comment with what changed and the sha, and resolves the
thread. A **deferred** finding gets a reply stating the decision it needs and the
thread stays open — it is the one finding that most needs a human to see it.

A thread is resolved only once its commit is on the remote, so `fix` pushes the
head branch itself — but only once the suite is green — and then answers:

```
/review:fix 123                 # fixes, commits, pushes when green, answers
```

When it cannot push — the suite went red, the branch diverged from origin, or
you passed `--no-push` — it acknowledges nothing and says so, and you finish
with `/review:fix 123 --ack-only` after pushing. `--no-ack` skips GitHub
entirely; `--no-push` keeps the commits local.

What it will not do:

- **It never merges or force-pushes.** Its one push is a fast-forward of the
  PR's own head branch from a green tree; a rejected push is reported, not
  forced around.
- **It never resolves a thread it cannot back.** Not a deferral, not a thread
  this run did not fix, and not a commit that exists only on your machine.
  Acknowledgements are recorded in the ledger, so no reviewer is answered twice —
  even when `monitor-pr` is driving.
- **It never commits a red suite.** It establishes a green baseline first (you
  cannot refactor on red), then iterates on each change until the tests pass. A
  failing test is not a reason to revert or defer.
- **It never guesses a design.** A finding with two defensible answers —
  outbox table vs. CDC vs. accept the window — is deferred with the question
  stated, not half-implemented and not left as a bare `TODO`.
- **It never hand-edits a generated artifact.** Those are regenerated by the
  repo's own command, or deferred when no command can be found.

Refactorings come from Fowler's *Refactoring* and Kerievsky's *Refactoring to
Patterns*, applied in the language's idiom where the two diverge — in Rust a
string-typed state becomes an `enum` with exhaustive `match`, not a trait
hierarchy. Prose follows Zinsser's *On Writing Well*, reaching no further than
the flagged line and its paragraph, and preserving the claim the passage made.

### The findings ledger

```
~/.claude/review-findings/<owner>__<repo>/pr-<n>.json
```

`review` writes it, `fix` consumes it, `monitor-pr` appends to it. It lives
outside every repository, so it survives compaction, `git clean`, and worktree
switches — which is what makes `fix` resumable and lets a killed run pick up
without double-committing.

**It may contain source excerpts from the repository under review.** A finding
quotes the offending line in its body or suggested change, and the ledger keeps
the findings as the review posted them, so the directory is created mode `700`
and each file mode `600`. Nothing redacts a credential a finding quotes: if the
diff contains one, the ledger can too, exactly as the posted review does.
Nothing is written to it that a reviewer could not already read in the diff or
the posted review.

## Monitor a PR (post-open)

Where `review` *produces* a review, `monitor-pr` *reacts* to what lands on a PR you
opened — CI failures and incoming review comments — and shepherds it to green:

```
> /monitor-pr 45
> watch PR #45 for comments and check failures and fix them as they come
> /monitor-pr 45 --critical-only        # act only on CI failures + blocking bot threads
```

It baselines the PR, then on each `/loop` tick polls CI + review threads
(`skills/monitor-pr/scripts/poll-pr.sh`, read-only on GitHub), appends what it
found to the findings ledger, and calls `/review:fix` to do the editing. **It edits nothing itself** — the division is
`monitor-pr` polls and pushes, `fix` fixes. CI failures and the bot's own review
threads are handled automatically; human comments and nits are reported for your
decision and never reach `fix` until you agree.

`monitor-pr` calls `fix` with `--no-push`, so it keeps the push itself and
acknowledges afterwards: **every comment whose fix ships gets answered** — the review
thread is resolved, or, if it isn't inline/resolvable, a new comment replies
`@author` with the sha. `.claude/pr-monitor/pr-<n>.md` is a human-readable mirror of
the ledger, deleted once everything is handled and CI is green; the ledger stays as
the record. It never merges or force-pushes — that stays with you.

## How it works

```
/review:review <PR_URL>
  │
  ├─ scripts/review-pipeline init → session dir, capture the PR (diff, metadata)
  ├─ scripts/review-pipeline start → passes (parallel)
  │    lenses ×5 · conventions · docs-drift
  │    → coordinator (Opus) → judge (Sonnet)
  ├─ write the findings ledger
  ├─ post the unified review
  └─ scripts/review-pipeline end → forget the session

/review:fix [<PR>]            reads the ledger → routes → commits one per finding
                              → suite once per partition → green → pushes
                              → replies to and resolves the threads it answered
/monitor-pr <PR>              polls → appends to the ledger → calls fix --no-push
                              → pushes
                              → acknowledges what the push made visible
```

Every shell step in `review`, `fix`, `monitor-pr` and `docs-drift` is one
command with literal arguments, the values filled in from the `key=value` lines
an earlier command printed. A Claude Code session isolated in a worktree refuses
compound commands, `$(…)`, shell variables, pipes and redirection, so what used
to be shell lives in the scripts instead:

- `review-pipeline init`/`end` set up, capture and forget a review session.
- `findings_ledger.py init` resolves the PR, its ledger, a run id and a private
  scratch directory for `fix` and `monitor-pr`; `run` executes the test or build
  command recorded in the ledger; `push-gate` checks `fix` may push.
- `pr_threads.py` fetches, replies to and resolves review threads itself.
- `poll-pr.sh --out` writes the snapshot, with each failing Actions job's log
  classified, for `findings_ledger.py append --from … --check/--thread`.
- `docs_inventory.py --pr-url` does standalone `docs-drift`'s setup.

Commit messages, reply bodies and PR comments go in files under the scratch
directory, written with the Write tool and named by `-F`/`--body-file`.

## Progress pane

An optional pane beside the chat draws `/review:review` as a diagram while it
runs: each stage with its duration, the seven passes as they finish, and
whether the coordinator and judge ran or were skipped.

It is off by default. Turn on **Review progress pane** for the `review` plugin
in `/config`; the change applies at once, with no restart. Off, it hooks
nothing a review passes through.

- The pane opens when a review starts. `/review-progress` reopens it, and
  `/review-progress demo` plays a simulated run.
- It follows the skill's own commands, then, once `review-pipeline start`
  names the session directory, the files the pipeline writes there each
  second: `run-status.json` for the stage and the pass list, and
  `sessions/<pass>.json` as each pass finishes.
- A PR split into windows shows a window count instead of per-pass rows.

The pane is a hooks module, `hooks/progress.tsx`. Changing a stage name or a
`run-status.json` field in `pipeline/runner.go` changes what it shows;
`TestStagesAndPassListForTheProgressPane` fails when either moves.

## The pipeline binary

`scripts/review-pipeline` is a launcher that resolves a binary matching the
plugin version, so the skill and binary never drift, then execs it. It tries, in
order:

1. `$REVIEW_PIPELINE`, used as-is (point it at a local build).
2. The cache, `${REVIEW_PIPELINE_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/review-pipeline}/<version>/<os>_<arch>/review-pipeline`.
3. The release asset of tag `review-v<version>`, fetched with
   `gh release download` from `$REVIEW_PIPELINE_REPO` (default: the `repository`
   in `plugin.json`) and checked against `SHA256SUMS`. A mismatch aborts rather
   than falling through. The verified binary is cached.
4. `go build` of `pipeline/`, with the release build's flags. Also cached.

If none works the launcher exits with `no review-pipeline binary` and says to
check `gh` auth and that the release exists, or to install Go. Supported
platforms are darwin and linux on amd64 and arm64.

## Releasing

Bumping `version` in `.claude-plugin/plugin.json` (and the matching entry in the
root `.claude-plugin/marketplace.json`) and merging to `main` runs the `release`
job in `.github/workflows/review.yml`, which publishes `review-v<version>` with
`review-pipeline_<os>_<arch>` for four platforms and `SHA256SUMS`. Merge the bump
only with the pipeline changes it ships, and until the release exists the
launcher falls back to `go build`. Pull requests touching `review/**` run the
`test` job.

## Requirements

- **`gh` CLI**, authenticated (`gh auth status`) with access to this repository
  — PR data comes from `gh pr`, and the binary from `gh release download`.
- **Go**, only when the release asset can't be downloaded.
- **Python 3.14+** — the review formatter (`scripts/review_formatter.py`, standard
  library only) builds and posts the structured GitHub review.
- The `claude` CLI, which the pipeline runs for each pass.

## Notes

- Semgrep and dependency-audit scanning left the plugin with `security-scan`
  (removed in 0.16.0). The security lens reviews the diff by reading it.
- Fix agents edit; they never commit and never run the test suite. The `fix`
  orchestrator commits each finding and runs the suite once per partition,
  bisecting the partition if it goes red.
- `fix` is the only skill in the plugin that writes to the repository, and it is
  `disable-model-invocation` — it fires only when you ask for it by name, or when
  `monitor-pr` delegates to it.
- Test execution and coverage/test-gap analysis are intentionally out of scope —
  CI already runs the suite and measures coverage, so the review doesn't duplicate it.
