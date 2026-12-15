// Command review-pipeline runs /review:review's passes and plumbing.
//
//	review-pipeline init  [--pr-url URL]
//	review-pipeline start --out-dir D --pr N --model M [--offline]
//	review-pipeline wait  --out-dir D [--timeout 9m]
//	review-pipeline end   [--pr-url URL]
//	review-pipeline run   --out-dir D --pr N --model M [--offline]
//	review-pipeline prompts|candidates|coordinator-check|payload --out-dir D --pr N
//
// init joins or creates the review session for a PR, captures the PR with gh
// (online), and prints the values later steps pass as literal arguments; end
// forgets the session. Offline, RB_DIFF, RB_PR_JSON and RB_PR_NUMBER name the
// PR instead of --pr-url.
//
// start launches run detached and returns; wait blocks until it finishes or
// the timeout passes, so an orchestrator whose tool calls time out can poll.
// run renders every prompt, runs each pass as a headless `claude -p` session,
// numbers the candidates, runs the coordinator and judge, and writes
// review-payload.json and sessions.json (each session's cost and usage). The
// remaining subcommands run one step, for debugging a run by hand.
package main

import (
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func main() {
	os.Exit(cli(os.Args[1:], os.Stdout, os.Stderr))
}

func cli(args []string, stdout, stderr io.Writer) int {
	if len(args) == 0 {
		fmt.Fprintln(stderr, "usage: review-pipeline init|start|wait|end|run|prompts|context|candidates|coordinator-check|payload [flags]")
		return 2
	}
	cmd := args[0]
	if cmd == "init" || cmd == "end" {
		return sessionCLI(cmd, args[1:], stdout, stderr)
	}
	fs := flag.NewFlagSet(cmd, flag.ContinueOnError)
	fs.SetOutput(stderr)
	cfg := runConfig{}
	fs.StringVar(&cfg.out, "out-dir", "", "session output directory")
	fs.StringVar(&cfg.pr, "pr", "", "PR number")
	fs.StringVar(&cfg.model, "model", "", "model id recorded in the payload")
	fs.StringVar(&cfg.assets, "assets", "", "prompt template directory to use instead of the embedded templates")
	fs.StringVar(&cfg.claude, "claude", envOr("REVIEW_CLAUDE", "claude"), "claude executable")
	fs.BoolVar(&cfg.offline, "offline", false, "append the no-network line to every prompt")
	fs.IntVar(&cfg.maxTurns, "max-turns", 0, "cap each pass's turns; 0 is no cap")
	fs.DurationVar(&cfg.panelTimeout, "pass-timeout", 20*time.Minute, "time limit per review pass")
	fs.DurationVar(&cfg.coordTimeout, "coordinator-timeout", 20*time.Minute, "time limit per coordinator dispatch")
	fs.DurationVar(&cfg.judgeTimeout, "judge-timeout", 15*time.Minute, "time limit for the judge")
	fs.DurationVar(&cfg.stagger, "stagger", 10*time.Second, "delay before lenses 2-5 start, so they reuse lens 1's cached prompt prefix")
	timeout := fs.Duration("timeout", 9*time.Minute, "wait: how long to block")
	poll := fs.Duration("poll", 5*time.Second, "wait: status poll interval")
	if err := fs.Parse(args[1:]); err != nil {
		return 2
	}
	if cfg.out == "" || (cmd != "wait" && cfg.pr == "") {
		fmt.Fprintln(stderr, "--out-dir and --pr are required")
		return 2
	}
	cfg.repo, _ = os.Getwd()
	fail := func(err error) int { fmt.Fprintln(stderr, "error:", err); return 1 }

	switch cmd {
	case "start", "run":
		if cfg.model == "" {
			fmt.Fprintln(stderr, "--model is required")
			return 2
		}
		if cmd == "run" {
			if err := run(cfg); err != nil {
				return fail(err)
			}
			return 0
		}
		self, err := os.Executable()
		if err != nil {
			return fail(err)
		}
		line, err := start(cfg, self, args[1:])
		if err != nil {
			return fail(err)
		}
		fmt.Fprintln(stdout, line)
	case "wait":
		result, lines := wait(cfg.out, *timeout, *poll)
		fmt.Fprintln(stdout, strings.Join(lines, "\n"))
		return map[waitResult]int{waitDone: 0, waitFailed: 1, waitRunning: 3, waitLost: 4}[result]
	case "prompts":
		names, err := renderPrompts(cfg.assets, cfg.out, cfg.repo, cfg.pr, cfg.offline)
		if err != nil {
			return fail(err)
		}
		fmt.Fprintf(stdout, "prompts in %s: %s\n", filepath.Join(cfg.out, "prompts"), strings.Join(names, ", "))
	case "context":
		if _, err := writeReviewDiff(cfg.out); err != nil {
			return fail(err)
		}
		if err := writeReviewContext(cfg.out, cfg.repo); err != nil {
			return fail(err)
		}
		fmt.Fprintln(stdout, filepath.Join(cfg.out, "review-context.xml"))
	case "candidates":
		counts, missing, floored, err := buildCandidates(cfg.out, cfg.pr)
		if err != nil {
			return fail(err)
		}
		fmt.Fprintln(stdout, candidatesLine(counts, missing, floored))
	case "coordinator-check":
		status, ids, prompt, err := checkCoordinator(cfg.assets, cfg.out, cfg.pr)
		switch {
		case err != nil:
			return fail(err)
		case status == coordMissing:
			fmt.Fprintln(stdout, "coordinator file missing or unparseable")
			return 2
		case status == coordDispatch:
			fmt.Fprintf(stdout, "unaccounted: %s; dispatch %s\n", strings.Join(ids, " "), prompt)
		case len(ids) == 0:
			fmt.Fprintln(stdout, "all candidates accounted")
		default:
			fmt.Fprintln(stdout, "stopping; still unaccounted, kept: "+strings.Join(ids, " "))
		}
	case "payload":
		if cfg.model == "" {
			fmt.Fprintln(stderr, "--model is required")
			return 2
		}
		payload, n, err := buildPayload(cfg.out, cfg.pr, cfg.model)
		if err != nil {
			return fail(err)
		}
		fmt.Fprintln(stdout, payloadLine(payload, n))
	default:
		fmt.Fprintln(stderr, "unknown command:", cmd)
		return 2
	}
	return 0
}

func envOr(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}
