package main

// The runner replaces a model orchestrator, so its failure paths are the ones
// that matter: a pass that crashes, hangs or prints junk; a coordinator that
// writes nothing or skips ids; and a detached run that dies before recording
// its outcome.

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func fake(t *testing.T, name string) string {
	t.Helper()
	p, _ := filepath.Abs(filepath.Join("testdata", name))
	os.Chmod(p, 0o755)
	return p
}

func runCfg(t *testing.T) runConfig {
	t.Helper()
	t.Setenv("FAKE_LOG", filepath.Join(t.TempDir(), "calls.log"))
	out := newDir(t)
	os.WriteFile(filepath.Join(out, "pr.files"), []byte("src/app.py\n"), 0o644)
	return runConfig{out: out, pr: pr, model: "claude-opus-5-5",
		claude: fake(t, "fake-claude"), repo: t.TempDir(), panelTimeout: time.Minute,
		coordTimeout: time.Minute, judgeTimeout: time.Minute}
}

func passes(ss []session) []string {
	var out []string
	for _, s := range ss {
		out = append(out, s.Pass)
	}
	return out
}

func joined(lines []string) string { return strings.Join(lines, "\n") }

func TestRunRecordsEveryPassAndThePayload(t *testing.T) {
	cfg := runCfg(t)
	cfg.maxTurns = 5
	t.Setenv("CLAUDECODE", "1")
	if err := run(cfg); err != nil {
		t.Fatal(err)
	}
	st, ok := readStatus(cfg.out)
	if !ok || st.State != "done" {
		t.Fatalf("status = %+v", st)
	}
	out := joined(st.Lines)
	for _, want := range []string{"languages: python", "5 candidates (panel 5)",
		"coordinator ok, kept 4, dropped 1, judge restored 1", "passes: 9 sessions, $0.90"} {
		if !strings.Contains(out, want) {
			t.Errorf("lines lack %q:\n%s", want, out)
		}
	}
	var ss []session
	if err := readInto(filepath.Join(cfg.out, "sessions.json"), &ss); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(passes(ss), " "); got != "panelist-1-logic panelist-2-contracts panelist-3-reliability panelist-4-security panelist-5-tests docs-drift conventions coordinator judge" {
		t.Errorf("passes = %s", got)
	}
	if ss[0].Status != "ok" || ss[0].NumTurns != 3 || ss[0].Reply != "done" || ss[0].Usage["input_tokens"] != 1.0 || ss[5].Model != "haiku" || ss[7].Model != "opus" {
		t.Errorf("session = %+v / %+v", ss[0], ss[7])
	}
	log, _ := os.ReadFile(os.Getenv("FAKE_LOG"))
	if !strings.Contains(string(log), "--add-dir "+cfg.out+" --") || strings.Contains(string(log), "claudecode=1") {
		t.Errorf("calls:\n%s", log)
	}
	// Only the five lenses get the shared system prompt.
	if n := strings.Count(string(log), "--append-system-prompt-file "+filepath.Join(cfg.out, "prompts", sharedPrompt+".md")+" --max-turns 5"); n != len(lenses) {
		t.Errorf("%d sessions got the shared system prompt:\n%s", n, log)
	}
	if _, err := os.Stat(filepath.Join(cfg.out, "review-payload.json")); err != nil {
		t.Error("no payload")
	}
}

// The progress pane (hooks/progress.tsx) maps these stage names onto its
// diagram and seeds its pass rows from the passes stage's list; changing
// either here means changing the pane too.
func TestStagesAndPassListForTheProgressPane(t *testing.T) {
	cfg := runCfg(t)
	var stages []string
	var listed []statusPass
	record := func(s string, ps ...statusPass) {
		stages = append(stages, s)
		if len(ps) > 0 {
			listed = ps
		}
	}
	if _, _, err := runOne(cfg, true, record); err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(stages, " "); got != "prompts passes candidates coordinator judge" {
		t.Errorf("stages = %s", got)
	}
	var names []string
	for _, p := range listed {
		names = append(names, p.Name+"/"+p.Model)
	}
	want := "panelist-1-logic/sonnet panelist-2-contracts/sonnet panelist-3-reliability/sonnet " +
		"panelist-4-security/sonnet panelist-5-tests/sonnet docs-drift/haiku conventions/sonnet"
	if got := strings.Join(names, " "); got != want {
		t.Errorf("passes = %s", got)
	}
}

func readInto(path string, v any) error {
	b, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(b, v)
}

func TestLargePRRunsOncePerWindowAndMerges(t *testing.T) {
	cfg := runCfg(t)
	cfg.stagger = time.Millisecond
	os.WriteFile(filepath.Join(cfg.out, "pr.diff"), []byte(newFileDiff("x.py", bigFile)+newFileDiff("y.py", bigFile)), 0o644)
	os.WriteFile(filepath.Join(cfg.out, "pr.files"), []byte("x.py\ny.py\n"), 0o644)
	if err := run(cfg); err != nil {
		t.Fatal(err)
	}
	st, _ := readStatus(cfg.out)
	out := joined(st.Lines)
	for _, want := range []string{"languages: python; 2 windows", "w1: 5 candidates (panel 5)", "w2: 5 candidates (panel 5)",
		"coordinator ok, kept 5, dropped 5, judge restored 0", "passes: 17 sessions, $1.70"} {
		if !strings.Contains(out, want) {
			t.Errorf("lines lack %q:\n%s", want, out)
		}
	}
	var ss []session
	readInto(filepath.Join(cfg.out, "sessions.json"), &ss)
	got := strings.Join(passes(ss), " ")
	if !strings.HasPrefix(got, "w1/panelist-1-logic") || !strings.Contains(got, "w1/docs-drift") || strings.Contains(got, "w2/docs-drift") ||
		!strings.HasSuffix(got, "w2/coordinator w2/judge") {
		t.Errorf("passes = %s", got)
	}
	// Both windows found the same five issues in a.py, which neither owns.
	if cands := loadCandidates(cfg.out, pr); len(cands) != 10 {
		t.Errorf("%d merged candidates", len(cands))
	}
	if get(t, cfg.out, "windows.json")["total"] != 2.0 {
		t.Error("windows.json")
	}
}

func TestCoordinatorThatWritesNothingIsRetriedOnceThenEverythingKept(t *testing.T) {
	cfg := runCfg(t)
	t.Setenv("FAKE_COORD", "none")
	lines, ss, err := runReview(cfg)
	if err != nil {
		t.Fatal(err)
	}
	got := strings.Join(passes(ss), " ")
	if !strings.HasSuffix(got, "coordinator coordinator-retry") {
		t.Errorf("passes = %s", got)
	}
	if !strings.Contains(joined(lines), "coordinator failed twice") || !strings.Contains(joined(lines), "coordinator failed, kept 5") {
		t.Errorf("lines:\n%s", joined(lines))
	}
}

func TestSkippedIdsGetARestDispatch(t *testing.T) {
	cfg := runCfg(t)
	t.Setenv("FAKE_COORD", "partial")
	lines, ss, err := runReview(cfg)
	if err != nil {
		t.Fatal(err)
	}
	if got := strings.Join(passes(ss), " "); !strings.HasSuffix(got, "coordinator coordinator-rest-8") {
		t.Errorf("passes = %s", got)
	}
	if !strings.Contains(joined(lines), "kept 5, dropped 0") {
		t.Errorf("lines:\n%s", joined(lines))
	}
}

func TestFailedPassCostsOnlyItsFindings(t *testing.T) {
	cfg := runCfg(t)
	t.Setenv("FAKE_FAIL", "security.json")
	lines, _, err := runReview(cfg)
	if err != nil {
		t.Fatal(err)
	}
	out := joined(lines)
	if !strings.Contains(out, "pass panelist-4-security error: exit status 1") || !strings.Contains(out, "4 candidates (panel 4); missing lenses: Security & Trust Boundaries") {
		t.Errorf("lines:\n%s", out)
	}
	if b, _ := os.ReadFile(filepath.Join(cfg.out, "sessions", "panelist-4-security.stderr")); string(b) != "boom\n" {
		t.Errorf("stderr = %q", b)
	}
}

func TestNoCandidatesSkipsCoordinatorAndJudge(t *testing.T) {
	cfg := runCfg(t)
	t.Setenv("FAKE_EMPTY", "1")
	_, ss, err := runReview(cfg)
	if err != nil || len(ss) != 7 {
		t.Fatalf("%v %v", passes(ss), err)
	}
}

func TestHungPassIsKilled(t *testing.T) {
	cfg := runCfg(t)
	t.Setenv("FAKE_SLEEP", "30")
	s := runPass(cfg, "slow", "sonnet", "Write /dev/null/x.json", "", 300*time.Millisecond)
	if s.Status != "timeout" || !strings.Contains(s.Error, "killed after 300ms") {
		t.Fatalf("%+v", s)
	}
}

func TestUnparseableOutputIsAnError(t *testing.T) {
	cfg := runCfg(t)
	cfg.claude = "/bin/echo"
	if s := runPass(cfg, "echo", "sonnet", "", "", time.Minute); s.Status != "error" || !strings.HasPrefix(s.Error, "unparseable output") {
		t.Fatalf("%+v", s)
	}
	cfg.claude = filepath.Join(t.TempDir(), "missing")
	if s := runPass(cfg, "missing", "sonnet", "", "", time.Minute); s.Status != "error" || s.Error == "" {
		t.Fatalf("%+v", s)
	}
}

func TestErrorResultIsAnError(t *testing.T) {
	script := filepath.Join(t.TempDir(), "claude")
	os.WriteFile(script, []byte("#!/bin/sh\necho '{\"subtype\":\"error_max_turns\",\"is_error\":true,\"total_cost_usd\":0.5}'\n"), 0o755)
	cfg := runCfg(t)
	cfg.claude = script
	if s := runPass(cfg, "capped", "sonnet", "", "", time.Minute); s.Status != "error" || s.Error != "error_max_turns" || s.CostUSD != 0.5 {
		t.Fatalf("%+v", s)
	}
}

func TestRunFailsWithoutTemplates(t *testing.T) {
	cfg := runCfg(t)
	cfg.assets = t.TempDir()
	if err := run(cfg); err == nil {
		t.Fatal("expected an error")
	}
	if st, _ := readStatus(cfg.out); st.State != "failed" || st.Error == "" {
		t.Fatalf("%+v", st)
	}
	if r, lines := wait(cfg.out, time.Second, time.Millisecond); r != waitFailed || !strings.HasPrefix(lines[len(lines)-1], "failed: ") {
		t.Fatalf("%v %v", r, lines)
	}
}

func TestStartDetachesAndWaitCollectsTheOutcome(t *testing.T) {
	cfg := runCfg(t)
	t.Setenv("FAKE_OUT", cfg.out)
	line, err := start(cfg, fake(t, "fake-self"), []string{"--pr", "7"})
	if err != nil || !strings.HasPrefix(line, "started (pid ") {
		t.Fatalf("%q %v", line, err)
	}
	r, lines := wait(cfg.out, 10*time.Second, 20*time.Millisecond)
	if r != waitDone || joined(lines) != "args: run --pr 7" {
		t.Fatalf("%v %v", r, lines)
	}
	if line, _ := start(cfg, "unused", nil); line != "already finished; run wait" {
		t.Errorf("restart = %q", line)
	}
}

func TestStartDoesNotDoubleLaunchALiveRun(t *testing.T) {
	cfg := runCfg(t)
	writeStatus(cfg.out, runStatus{State: "running", Stage: "passes", PID: os.Getpid()})
	if line, _ := start(cfg, "unused", nil); !strings.HasPrefix(line, "already running") {
		t.Errorf("line = %q", line)
	}
	if r, lines := wait(cfg.out, 50*time.Millisecond, 10*time.Millisecond); r != waitRunning || lines[0] != "still running: passes" {
		t.Errorf("%v %v", r, lines)
	}
}

func TestStartReportsALaunchFailure(t *testing.T) {
	cfg := runCfg(t)
	if _, err := start(cfg, filepath.Join(t.TempDir(), "missing"), nil); err == nil {
		t.Error("expected an error")
	}
	cfg.out = filepath.Join(t.TempDir(), "absent")
	if _, err := start(cfg, "unused", nil); err == nil {
		t.Error("expected an error for a missing out dir")
	}
}

func TestWaitReportsALostRun(t *testing.T) {
	out := t.TempDir()
	if r, _ := wait(out, time.Second, time.Millisecond); r != waitLost {
		t.Errorf("no status: %v", r)
	}
	writeStatus(out, runStatus{State: "running", Stage: "coordinator", PID: 999999})
	if r, lines := wait(out, time.Second, time.Millisecond); r != waitLost || !strings.Contains(lines[0], "exited during coordinator") {
		t.Errorf("%v %v", r, lines)
	}
	if orStage("") != "starting" {
		t.Error("orStage")
	}
}

func TestLastJSONSkipsTrailingNoise(t *testing.T) {
	got := lastJSON([]byte("{\"a\":1}\n{\"b\":2}\nnot json\n"))
	if string(got) != `{"b":2}` {
		t.Errorf("got %s", got)
	}
	if string(lastJSON([]byte(" junk "))) != "junk" {
		t.Error("fallback")
	}
}

func TestCLI(t *testing.T) {
	out := coordDir(t)
	call := func(args ...string) (int, string) {
		var o, e bytes.Buffer
		code := cli(args, &o, &e)
		return code, o.String() + e.String()
	}
	base := []string{"--out-dir", out, "--pr", pr, "--assets", ""}
	cases := []struct {
		args []string
		code int
		want string
	}{
		{nil, 2, "usage"},
		{[]string{"prompts", "--bogus"}, 2, "flag provided but not defined"},
		{[]string{"prompts"}, 2, "--out-dir and --pr are required"},
		{append([]string{"bogus"}, base...), 2, "unknown command"},
		{append([]string{"run"}, base...), 2, "--model is required"},
		{append([]string{"payload"}, base...), 2, "--model is required"},
		{append([]string{"prompts"}, base...), 0, "prompts in "},
		{append([]string{"candidates"}, base...), 0, "4 candidates (panel 4)"},
		{append([]string{"coordinator-check"}, base...), 2, "coordinator file missing"},
		{append([]string{"payload", "--model", "m"}, base...), 0, "coordinator failed"},
		{[]string{"wait", "--out-dir", out, "--timeout", "0s"}, 4, "no run started"},
		{append([]string{"prompts", "--assets", t.TempDir()}, base[:4]...), 1, "error:"},
	}
	for _, c := range cases {
		if code, got := call(c.args...); code != c.code || !strings.Contains(got, c.want) {
			t.Errorf("%v: %d %q", c.args, code, got)
		}
	}
	put(t, out, "coordinator-7.json", map[string]any{"kept": []any{"c1"}})
	if code, got := call(append([]string{"coordinator-check"}, base...)...); code != 0 || !strings.HasPrefix(got, "unaccounted: c2 c3 c4; dispatch ") {
		t.Errorf("%d %q", code, got)
	}
	put(t, out, "coordinator-7-rest.json", map[string]any{"kept": []any{"c1"}})
	if code, got := call(append([]string{"coordinator-check"}, base...)...); code != 0 || !strings.HasPrefix(got, "stopping; still unaccounted") {
		t.Errorf("%d %q", code, got)
	}
	put(t, out, "coordinator-7.json", map[string]any{"kept": []any{"c1", "c2", "c3", "c4"}})
	if code, got := call(append([]string{"coordinator-check"}, base...)...); code != 0 || got != "all candidates accounted\n" {
		t.Errorf("%d %q", code, got)
	}

	cfg := runCfg(t)
	runArgs := []string{"run", "--out-dir", cfg.out, "--pr", pr, "--assets", "", "--claude", cfg.claude, "--model", "m"}
	if code, got := call(runArgs...); code != 0 || got != "" {
		t.Errorf("run: %d %q", code, got)
	}
	if code, got := call("wait", "--out-dir", cfg.out); code != 0 || !strings.Contains(got, "passes: 9 sessions") {
		t.Errorf("wait: %d %q", code, got)
	}
	if code, got := call("start", "--out-dir", cfg.out, "--pr", pr, "--model", "m"); code != 0 || got != "already finished; run wait\n" {
		t.Errorf("start: %d %q", code, got)
	}
	runArgs[len(runArgs)-5] = t.TempDir()
	if code, _ := call(runArgs...); code != 1 {
		t.Errorf("failed run: %d", code)
	}
}

func TestEnvOr(t *testing.T) {
	t.Setenv("REVIEW_TEST_ENV", "x")
	if envOr("REVIEW_TEST_ENV", "y") != "x" || envOr("REVIEW_TEST_UNSET", "y") != "y" {
		t.Error("envOr")
	}
}
