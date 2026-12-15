# Peerless

Peerless is a pull-request reviewer. A Go program, `review-pipeline`, runs
seven review passes as separate headless Claude Code sessions in parallel:
five lens panelists (contracts, logic, reliability, security, tests), docs
drift and repository conventions. An Opus coordinator then
reconciles their findings, and a Sonnet judge rules on any the coordinator
dropped. The program writes one review payload, which is posted to GitHub or,
offline, written as benchmark findings.

This directory is self-contained: its own Go module, prompts and skill. It can
be split out of review-evals unchanged; see [Running as a GitHub
Action](#running-as-a-github-action).

## Layout

| Path | What it is |
| --- | --- |
| `*.go` | `review-pipeline`, package `main` |
| `assets/` | Pass prompts and references, embedded into the binary |
| `testdata/` | Fake `claude` and self-relaunch stubs for the Go tests |
| `plugin/` | A Claude Code plugin marketplace with one plugin, `review` |
| `plugin/review/skills/review/SKILL.md` | The `/review:review` skill that captures the PR, drives the binary and posts or emits the result |
| `plugin/review/scripts/` | The skill's Python helpers, and `review-pipeline`, a launcher for the installed binary |

The prompts are embedded with `go:embed`, so the binary needs no files beside
it. `--assets <dir>` reads `prompts/` and `references/` from a directory
instead, to try a prompt edit without rebuilding.

## How review-evals runs it

```sh
BENCH=qodo SET=test scripts/run_reviewbench.sh 1 peerless
```

1. `Dockerfile` builds an image holding only `/review-pipeline`. Compose
   builds it as the `peerless` service, and `docker/evalbench.Dockerfile`
   copies the binary to `/usr/local/bin/review-pipeline`.
2. `run_reviewbench.sh` mounts `peerless/plugin` at `/opt/candidate`.
   `configs/models/peerless.yaml` registers it as a marketplace and enables
   `review`.
3. The outer Claude Code session runs `/review:review` offline. The skill calls
   `scripts/review-pipeline start --offline`, which execs the installed binary,
   and writes `findings.json` for the judge.

Runs report as `Peerless` on the dashboard, and complete full-set runs go to
the ledger.

## Development

```sh
make -C peerless test    # go vet, go test -cover, the plugin's pytest suite
make -C peerless build   # bin/review-pipeline; VERSION=... sets the payload's tool_version
```

To run the skill against a local build, set `REVIEW_PIPELINE` to the binary.

## Running as a GitHub Action

The binary already runs without the plugin: prompts are embedded, the version
is set at link time, and `run` does a whole review in one call. Moving Peerless
to an Action replaces the outer Claude Code session with a short driver:

1. Split this directory into its own repository, with its history:
   `git subtree split --prefix peerless -b peerless`.
2. Add a Docker action: an image with the Claude Code CLI, `gh`, Python 3 and
   `plugin/review/scripts/`, copying the binary from this directory's
   `Dockerfile` image.
3. Its entrypoint does SKILL.md's steps 1.3, 2 and 8 directly: capture the PR
   with `gh pr diff` and `gh pr view`, run `review-pipeline run`, then post with
   `review_formatter.py --post`.

The skill stays for interactive use, and review-evals keeps building the binary
from a pinned revision of the new repository.
