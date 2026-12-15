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
| `testdata/` | Fake `claude` and self-relaunch stubs for the Go tests |
| `Makefile` | `build` and `test` targets |
| `../skills/review/SKILL.md` | The `/review:review` skill that captures the PR, drives the binary and posts or emits the result |
| `../scripts/review-pipeline` | Launcher that resolves the binary for the plugin's version |

The prompts are embedded with `go:embed`, so the binary needs no files beside
it. `--assets <dir>` reads `prompts/` and `references/` from a directory
instead, to try a prompt edit without rebuilding.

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
