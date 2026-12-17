# review-pipeline

`review-pipeline` is the Go program behind `/review:review`. It runs seven
review passes as separate headless Claude Code sessions in parallel: five lens
panelists (contracts, logic, reliability, security, tests), docs drift and
repository conventions. An Opus coordinator then reconciles their findings, and
a Sonnet judge rules on any the coordinator dropped. The program writes one
review payload, which the skill posts to GitHub or, offline, writes as
benchmark findings.

## Layout

| Path | What it is |
| --- | --- |
| `*.go` | `review-pipeline`, package `main` |
| `assets/` | Pass prompts and references, embedded into the binary |
| `testdata/` | Fake `claude`, `gh` and self-relaunch stubs for the Go tests |
| `Makefile` | `build` and `test` targets |
| `../skills/review/SKILL.md` | The `/review:review` skill that drives the binary and posts or emits the result |
| `../scripts/review-pipeline` | Launcher that resolves the binary for the plugin's version |

The prompts are embedded with `go:embed`, so the binary needs no files beside
it. `--assets <dir>` reads `prompts/` and `references/` from a directory
instead, to try a prompt edit without rebuilding.

## Commands

| Command | What it does |
| --- | --- |
| `init [--pr-url URL]` | Joins this PR's unfinished session or makes a new one, captures the PR with `gh` online, and prints `key=value` lines for later steps |
| `start --out-dir D --pr N --model M [--offline]` | Launches `run` detached and returns |
| `wait --out-dir D [--timeout 9m]` | Blocks until the run finishes or the timeout passes; exit 0 done, 1 failed, 3 running, 4 lost |
| `end [--pr-url URL]` | Removes the session's state file so the next review starts fresh |
| `run`, `prompts`, `context`, `candidates`, `coordinator-check`, `payload` | One stage each, for debugging a run by hand |

`init` keeps its state in `/tmp/pr-review-<pr>-<sum>.env`, where `<sum>` is a
SHA-256 prefix of the PR URL, or of `RB_DIFF` offline. It reuses the session
that file names only while the file is under 180 minutes old and the run has
not finished, and it refuses a state file that is a symlink, not a regular
file, or owned by another user. A new session gets `/tmp/pr-review-<pr>-<id>`,
mode 0700. Online it writes `pr.diff`, `pr.files` and `pr-view.json` there with
`gh`; offline (`RB_DIFF` and `RB_PR_JSON` set, `RB_PR_NUMBER` naming the PR)
`reviewbench.py capture` writes them instead, and `init` echoes the `RB_*`
inputs as `rb_*=` lines.

These exist so the skill never needs a compound shell command: a Claude Code
session isolated in a worktree refuses any Bash call it cannot prove stays in
the worktree.

## Development

```sh
make -C review/pipeline test    # go vet, go test -cover
make -C review/pipeline build   # bin/review-pipeline
```

`build` stamps the payload's `tool_version` from `version` in
`../.claude-plugin/plugin.json`; override it with `VERSION=...`. The Python
helpers have their own suite:
`python3 -m unittest discover -s review/tests`.

To run the skill against a local build, set `REVIEW_PIPELINE` to the binary.
The launcher's full resolution order is in [../README.md](../README.md#the-pipeline-binary).

## Releases

`.github/workflows/review.yml` has two jobs:

- `test` runs on pull requests that touch `review/**`.
- `release` runs on a push to `main` that changes
  `review/.claude-plugin/plugin.json`, or by manual dispatch on `main`. It
  builds `review-pipeline_<os>_<arch>` for linux and darwin on amd64 and arm64,
  and publishes them with `SHA256SUMS` as release `review-v<version>`.

The launcher downloads that release for the installed plugin version, so a
version bump and the pipeline changes it ships must land together.

## Offline runs

With `--offline`, every pass prompt gets a no-network line, and the skill
writes `findings.json` for the benchmark judge instead of posting a review.
