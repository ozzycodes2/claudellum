package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

// Passes may read, search, run git and write their own output file. They may
// not spawn agents or edit the checkout; -p denies any tool not listed.
const (
	allowedTools    = "Read,Grep,Glob,Bash,Write,Skill"
	disallowedTools = "Task,Agent,Edit,MultiEdit,NotebookEdit,WebFetch,WebSearch"
)

type runConfig struct {
	assets, out, pr, model, claude, repo string
	offline                              bool
	maxTurns                             int
	panelTimeout, coordTimeout           time.Duration
	judgeTimeout, stagger                time.Duration
}

// session is one pass's headless Claude Code run, as sessions.json records it.
type session struct {
	Pass       string         `json:"pass"`
	Model      string         `json:"model"`
	Status     string         `json:"status"`
	CostUSD    float64        `json:"cost_usd"`
	NumTurns   int            `json:"num_turns"`
	DurationMS int64          `json:"duration_ms"`
	Usage      map[string]any `json:"usage,omitempty"`
	ModelUsage map[string]any `json:"model_usage,omitempty"`
	Reply      string         `json:"reply,omitempty"`
	Error      string         `json:"error,omitempty"`
}

type cliResult struct {
	Subtype      string         `json:"subtype"`
	IsError      bool           `json:"is_error"`
	DurationMS   int64          `json:"duration_ms"`
	NumTurns     int            `json:"num_turns"`
	Result       string         `json:"result"`
	TotalCostUSD float64        `json:"total_cost_usd"`
	Usage        map[string]any `json:"usage"`
	ModelUsage   map[string]any `json:"modelUsage"`
}

// childEnv drops the variables that mark a process as running inside Claude
// Code, which make a nested `claude` refuse to start.
func childEnv() []string {
	var env []string
	for _, kv := range os.Environ() {
		name, _, _ := strings.Cut(kv, "=")
		switch name {
		case "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT":
			continue
		}
		env = append(env, kv)
	}
	return env
}

// runPass runs one session. system, when set, is a file appended to the
// default system prompt.
func runPass(cfg runConfig, name, model, prompt, system string, timeout time.Duration) session {
	s := session{Pass: name, Model: model, Status: "ok"}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	args := []string{"-p", "--model", model, "--output-format", "json",
		"--allowedTools", allowedTools, "--disallowedTools", disallowedTools,
		"--add-dir", cfg.out}
	if system != "" {
		args = append(args, "--append-system-prompt-file", system)
	}
	if cfg.maxTurns > 0 {
		args = append(args, "--max-turns", fmt.Sprint(cfg.maxTurns))
	}
	cmd := exec.CommandContext(ctx, cfg.claude, args...)
	cmd.Dir, cmd.Env, cmd.Stdin = cfg.repo, childEnv(), strings.NewReader(prompt)
	// A killed session's own children (Bash tools, MCP servers) can hold its
	// pipes open; stop waiting on them shortly after the kill.
	cmd.WaitDelay = 10 * time.Second
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	start := time.Now()
	err := cmd.Run()
	dir := filepath.Join(cfg.out, "sessions")
	os.MkdirAll(dir, 0o755)
	os.WriteFile(filepath.Join(dir, name+".json"), stdout.Bytes(), 0o644)
	if stderr.Len() > 0 {
		os.WriteFile(filepath.Join(dir, name+".stderr"), stderr.Bytes(), 0o644)
	}
	var res cliResult
	if jerr := json.Unmarshal(lastJSON(stdout.Bytes()), &res); jerr == nil {
		s.CostUSD, s.NumTurns, s.DurationMS = res.TotalCostUSD, res.NumTurns, res.DurationMS
		s.Usage, s.ModelUsage, s.Reply = res.Usage, res.ModelUsage, strings.TrimSpace(res.Result)
		if res.IsError || (res.Subtype != "" && res.Subtype != "success") {
			s.Status, s.Error = "error", res.Subtype
		}
	} else if err == nil {
		s.Status, s.Error = "error", "unparseable output: "+jerr.Error()
	}
	if s.DurationMS == 0 {
		s.DurationMS = time.Since(start).Milliseconds()
	}
	if ctx.Err() == context.DeadlineExceeded {
		s.Status, s.Error = "timeout", fmt.Sprintf("killed after %s", timeout)
	} else if err != nil {
		s.Status = "error"
		if s.Error == "" {
			s.Error = err.Error()
		}
	}
	return s
}

// lastJSON returns the last line of out that parses as a JSON object, so a
// warning printed before the result does not hide it.
func lastJSON(out []byte) []byte {
	lines := bytes.Split(bytes.TrimSpace(out), []byte("\n"))
	for i := len(lines) - 1; i >= 0; i-- {
		if l := bytes.TrimSpace(lines[i]); len(l) > 0 && l[0] == '{' && json.Valid(l) {
			return l
		}
	}
	return bytes.TrimSpace(out)
}

type job struct {
	name, model, prompt, system string
	delay                       time.Duration
}

func runParallel(cfg runConfig, jobs []job, timeout time.Duration) []session {
	out := make([]session, len(jobs))
	var wg sync.WaitGroup
	for i, j := range jobs {
		wg.Add(1)
		go func(i int, j job) {
			defer wg.Done()
			time.Sleep(j.delay)
			out[i] = runPass(cfg, j.name, j.model, j.prompt, j.system, timeout)
		}(i, j)
	}
	wg.Wait()
	return out
}

// --- run status --------------------------------------------------------------

// runStatus is run-status.json. Besides wait, the review plugin's progress
// pane (hooks/progress.tsx) reads `state`, `stage`, `passes` and `error`
// while the run is live, so a change to the stage names or these fields
// changes what it shows.
type runStatus struct {
	State   string       `json:"state"` // starting, running, done, failed
	Stage   string       `json:"stage,omitempty"`
	Passes  []statusPass `json:"passes,omitempty"`
	PID     int      `json:"pid,omitempty"`
	Lines   []string `json:"lines,omitempty"`
	CostUSD float64  `json:"cost_usd,omitempty"`
	Error   string   `json:"error,omitempty"`
}

// statusPass names one session of the passes stage, as its
// sessions/<name>.json will be named when it finishes.
type statusPass struct {
	Name  string `json:"name"`
	Model string `json:"model"`
}

// stageFunc records the stage a run entered; passes, when given, lists the
// sessions that stage runs.
type stageFunc func(stage string, passes ...statusPass)

func statusPath(out string) string { return filepath.Join(out, "run-status.json") }

func readStatus(out string) (runStatus, bool) {
	var st runStatus
	b, err := os.ReadFile(statusPath(out))
	if err != nil || json.Unmarshal(b, &st) != nil {
		return st, false
	}
	return st, true
}

func writeStatus(out string, st runStatus) {
	b, _ := json.MarshalIndent(st, "", "  ")
	tmp := statusPath(out) + ".tmp"
	if os.WriteFile(tmp, append(b, '\n'), 0o644) == nil {
		os.Rename(tmp, statusPath(out))
	}
}

// --- the whole review --------------------------------------------------------

func promptText(out, name string) (string, error) {
	return readText(filepath.Join(out, "prompts", name+".md"))
}

// runReview runs every pass, the coordinator and the judge, then writes the
// payload. A failed pass costs only its findings; a failed coordinator keeps
// every candidate. A PR whose review context outgrows one window runs that
// pipeline once per window and merges the results. It returns the summary
// lines for the orchestrator.
func runReview(cfg runConfig) (lines []string, sessions []session, err error) {
	st := runStatus{State: "running", PID: os.Getpid()}
	stage := func(s string, passes ...statusPass) {
		st.Stage = s
		if len(passes) > 0 {
			st.Passes = passes
		}
		writeStatus(cfg.out, st)
	}
	defer func() {
		writeJSON(filepath.Join(cfg.out, "sessions.json"), sessions)
	}()

	stage("windows")
	if _, err = writeReviewDiff(cfg.out); err != nil {
		return
	}
	wins, err := planWindows(cfg.out, cfg.repo)
	if err != nil {
		return
	}
	if len(wins) == 1 {
		lines, sessions, err = runOne(cfg, true, stage)
		if err != nil {
			return
		}
	} else {
		if lines, sessions, err = runWindows(cfg, wins, stage); err != nil {
			return
		}
	}

	stage("payload")
	payload, n, err := buildPayload(cfg.out, cfg.pr, cfg.model)
	if err != nil {
		return
	}
	lines = append(lines, payloadLine(payload, n))
	return lines, sessions, nil
}

// runWindows reviews each window in out/windows/wK, windowParallel at a time,
// then merges them into out. Docs drift runs once, in the first window.
func runWindows(cfg runConfig, wins []windowDoc, stage stageFunc) (lines []string, sessions []session, err error) {
	dirs, err := writeWindowDirs(cfg.out, wins)
	if err != nil {
		return
	}
	var summary []map[string]any
	for _, w := range wins {
		summary = append(summary, map[string]any{"index": w.Index, "files": w.Files, "overflow": orEmptyStr(w.Overflow)})
	}
	if err = writeJSON(filepath.Join(cfg.out, "windows.json"), map[string]any{"total": len(wins), "windows": summary}); err != nil {
		return
	}
	primary, err := writeAnalysis(cfg.out, cfg.pr)
	if err != nil {
		return
	}
	lines = append(lines, fmt.Sprintf("languages: %s; %d windows", primary, len(wins)))
	stage(fmt.Sprintf("%d windows", len(wins)))

	type result struct {
		lines    []string
		sessions []session
		err      error
	}
	results := make([]result, len(dirs))
	sem := make(chan struct{}, windowParallel)
	var wg sync.WaitGroup
	for k, dir := range dirs {
		wg.Add(1)
		go func(k int, dir string) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			wcfg := cfg
			wcfg.out = dir
			r := &results[k]
			r.lines, r.sessions, r.err = runOne(wcfg, k == 0, func(string, ...statusPass) {})
		}(k, dir)
	}
	wg.Wait()
	for k, r := range results {
		prefix := fmt.Sprintf("w%d", k+1)
		for _, l := range r.lines {
			lines = append(lines, prefix+": "+l)
		}
		for _, s := range r.sessions {
			s.Pass = prefix + "/" + s.Pass
			sessions = append(sessions, s)
		}
		if r.err != nil {
			return lines, sessions, fmt.Errorf("window %d: %w", k+1, r.err)
		}
	}
	stage("merge")
	return lines, sessions, mergeWindows(cfg.out, cfg.pr, dirs)
}

func orEmptyStr(v []string) []string {
	if v == nil {
		return []string{}
	}
	return v
}

// runOne runs the passes, coordinator and judge over one out dir: the whole
// PR, or one window of it.
func runOne(cfg runConfig, withDocs bool, stage stageFunc) (lines []string, sessions []session, err error) {
	stage("prompts")
	if _, err = renderPrompts(cfg.assets, cfg.out, cfg.repo, cfg.pr, cfg.offline); err != nil {
		return
	}
	primary, err := writeAnalysis(cfg.out, cfg.pr)
	if err != nil {
		return
	}
	lines = append(lines, "languages: "+primary)

	var jobs []job
	for i, l := range lenses {
		name := fmt.Sprintf("panelist-%d-%s", i+1, l.slug)
		text, perr := promptText(cfg.out, name)
		if perr != nil {
			return lines, sessions, perr
		}
		// Lens 1 writes the shared system prompt to the cache; the rest read it.
		var delay time.Duration
		if i > 0 {
			delay = cfg.stagger
		}
		jobs = append(jobs, job{name, "sonnet", text, filepath.Join(cfg.out, "prompts", sharedPrompt+".md"), delay})
	}
	others := []job{{name: "conventions", model: "sonnet"}}
	if withDocs {
		others = append([]job{{name: "docs-drift", model: "haiku"}}, others...)
	}
	for _, p := range others {
		if p.prompt, err = promptText(cfg.out, p.name); err != nil {
			return
		}
		jobs = append(jobs, p)
	}
	var listed []statusPass
	for _, j := range jobs {
		listed = append(listed, statusPass{j.name, j.model})
	}
	stage("passes", listed...)
	sessions = append(sessions, runParallel(cfg, jobs, cfg.panelTimeout)...)
	for _, s := range sessions {
		if s.Status != "ok" {
			lines = append(lines, fmt.Sprintf("pass %s %s: %s", s.Pass, s.Status, s.Error))
		}
	}

	stage("candidates")
	counts, missing, floored, err := buildCandidates(cfg.out, cfg.pr)
	if err != nil {
		return
	}
	lines = append(lines, candidatesLine(counts, missing, floored))

	if len(loadCandidates(cfg.out, cfg.pr)) > 0 {
		stage("coordinator")
		coordinator := func(prompt, name string) {
			sessions = append(sessions, runPass(cfg, name, "opus", prompt, "", cfg.coordTimeout))
		}
		text, perr := promptText(cfg.out, "coordinator")
		if perr != nil {
			return lines, sessions, perr
		}
		coordinator(text, "coordinator")
		retried := false
		for {
			status, ids, prompt, cerr := checkCoordinator(cfg.assets, cfg.out, cfg.pr)
			if cerr != nil {
				return lines, sessions, cerr
			}
			if status == coordMissing {
				if retried {
					lines = append(lines, "coordinator failed twice; every candidate kept")
					break
				}
				retried = true
				coordinator(text, "coordinator-retry")
				continue
			}
			if status == coordDispatch {
				rest, rerr := readText(prompt)
				if rerr != nil {
					return lines, sessions, rerr
				}
				coordinator(rest, fmt.Sprintf("coordinator-rest-%d", len(sessions)))
				continue
			}
			if len(ids) > 0 {
				lines = append(lines, "coordinator stopped; still unaccounted, kept: "+strings.Join(ids, " "))
			}
			break
		}

		coord := asMap(readJSON(filepath.Join(cfg.out, "coordinator-"+cfg.pr+".json")))
		if _, n := finalIDs(loadCandidates(cfg.out, cfg.pr), coord, map[string]any{}); coord != nil && n.dropped > 0 {
			stage("judge")
			if text, err = promptText(cfg.out, "judge"); err != nil {
				return
			}
			sessions = append(sessions, runPass(cfg, "judge", "sonnet", text, "", cfg.judgeTimeout))
		}
	}
	return lines, sessions, nil
}

func totalCost(sessions []session) float64 {
	total := 0.0
	for _, s := range sessions {
		total += s.CostUSD
	}
	return total
}

// run executes the review in this process and records its outcome in
// run-status.json, where wait reads it.
func run(cfg runConfig) error {
	lines, sessions, err := runReview(cfg)
	cost := totalCost(sessions)
	lines = append(lines, fmt.Sprintf("passes: %d sessions, $%.2f", len(sessions), cost))
	st := runStatus{State: "done", Lines: lines, CostUSD: cost}
	if err != nil {
		st.State, st.Error = "failed", err.Error()
	}
	writeStatus(cfg.out, st)
	return err
}

func alive(pid int) bool {
	return pid > 0 && syscall.Kill(pid, 0) == nil
}

// start launches run detached from the calling shell, so the review outlives
// a tool call's time limit. Calling it again while a run is live or finished
// starts nothing.
func start(cfg runConfig, self string, runArgs []string) (string, error) {
	if st, ok := readStatus(cfg.out); ok {
		switch {
		case st.State == "done" || st.State == "failed":
			return "already finished; run wait", nil
		case alive(st.PID):
			return fmt.Sprintf("already running (pid %d, %s); run wait", st.PID, st.Stage), nil
		}
	}
	logf, err := os.OpenFile(filepath.Join(cfg.out, "run.log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return "", err
	}
	defer logf.Close()
	cmd := exec.Command(self, append([]string{"run"}, runArgs...)...)
	cmd.Dir, cmd.Stdout, cmd.Stderr = cfg.repo, logf, logf
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	writeStatus(cfg.out, runStatus{State: "starting"})
	if err := cmd.Start(); err != nil {
		return "", err
	}
	writeStatus(cfg.out, runStatus{State: "starting", PID: cmd.Process.Pid})
	pid := cmd.Process.Pid
	cmd.Process.Release()
	return fmt.Sprintf("started (pid %d); run wait", pid), nil
}

// waitResult is wait's outcome: done, failed, still running, or lost (the
// process died without recording an outcome).
type waitResult int

const (
	waitDone waitResult = iota
	waitFailed
	waitRunning
	waitLost
)

func wait(out string, timeout, poll time.Duration) (waitResult, []string) {
	deadline := time.Now().Add(timeout)
	for {
		st, ok := readStatus(out)
		switch {
		case ok && st.State == "done":
			return waitDone, st.Lines
		case ok && st.State == "failed":
			return waitFailed, append(st.Lines, "failed: "+st.Error)
		case !ok:
			return waitLost, []string{"no run started; run start"}
		case st.PID > 0 && !alive(st.PID):
			if again, ok := readStatus(out); ok && (again.State == "done" || again.State == "failed") {
				continue
			}
			return waitLost, []string{fmt.Sprintf("run (pid %d) exited during %s without finishing; see run.log", st.PID, st.Stage)}
		}
		if !time.Now().Before(deadline) {
			return waitRunning, []string{"still running: " + orStage(st.Stage)}
		}
		time.Sleep(poll)
	}
}

func orStage(s string) string {
	if s == "" {
		return "starting"
	}
	return s
}
