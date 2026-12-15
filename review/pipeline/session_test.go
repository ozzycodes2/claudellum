package main

// init replaces a shell block that guarded a sourced state file in shared
// /tmp, so the cases that matter are the ones an attacker or a stale run can
// set up: a planted or dangling symlink, a file someone else owns, a state
// file naming a finished or vanished run, and a capture that fails halfway.

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const testURL = "https://github.com/o/r/pull/7"

func sessionEnv(t *testing.T) (gh string) {
	t.Helper()
	root := t.TempDir()
	old := stateRoot
	stateRoot = root
	t.Cleanup(func() { stateRoot = old })
	for _, name := range append([]string{"RB_PR_NUMBER"}, offlineEnv...) {
		t.Setenv(name, "")
	}
	t.Setenv("FAKE_LOG", filepath.Join(t.TempDir(), "calls.log"))
	return fake(t, "fake-gh")
}

func kv(lines []string) map[string]string {
	m := map[string]string{}
	for _, l := range lines {
		k, v, _ := strings.Cut(l, "=")
		m[k] = v
	}
	return m
}

func ghCalls(t *testing.T) string {
	b, _ := os.ReadFile(os.Getenv("FAKE_LOG"))
	return string(b)
}

func mustInit(t *testing.T, gh string) map[string]string {
	t.Helper()
	lines, err := initSession(testURL, gh, "/repo", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	return kv(lines)
}

func TestInitCreatesASessionAndCapturesThePR(t *testing.T) {
	gh := sessionEnv(t)
	got := mustInit(t, gh)
	if got["mode"] != "online" || got["session"] != "new" || got["pr_number"] != "7" || got["pr_url"] != testURL || got["repo"] != "/repo" {
		t.Fatalf("lines = %v", got)
	}
	out := got["output_dir"]
	if out != filepath.Join(stateRoot, "pr-review-7-"+got["session_id"]) || !sessionRE.MatchString(got["session_id"]) {
		t.Errorf("output_dir %s, id %s", out, got["session_id"])
	}
	if fi, err := os.Stat(out); err != nil || fi.Mode().Perm() != 0o700 {
		t.Errorf("dir mode: %v %v", fi, err)
	}
	if fi, err := os.Stat(got["state"]); err != nil || fi.Mode().Perm() != 0o600 {
		t.Errorf("state mode: %v %v", fi, err)
	}
	st := readState(got["state"])
	if st["SESSION_ID"] != got["session_id"] || st["OUTPUT_DIR"] != out || st["PR_NUMBER"] != "7" {
		t.Errorf("state = %v", st)
	}
	files, _ := os.ReadFile(filepath.Join(out, "pr.files"))
	view, _ := os.ReadFile(filepath.Join(out, "pr-view.json"))
	diff, _ := os.ReadFile(filepath.Join(out, "pr.diff"))
	if string(files) != "src/app.py\n" || !strings.Contains(string(view), prViewFields) || !strings.HasPrefix(string(diff), "diff --git") {
		t.Errorf("capture: %q %q %q", files, view, diff)
	}
	if calls := ghCalls(t); strings.Count(calls, "\n") != 3 || !strings.Contains(calls, "pr diff "+testURL+" --name-only") {
		t.Errorf("gh calls:\n%s", calls)
	}
	if leftovers, _ := filepath.Glob(filepath.Join(out, ".tmp-*")); len(leftovers) > 0 {
		t.Errorf("temp files left: %v", leftovers)
	}
}

func TestInitRejoinsAnUnfinishedRun(t *testing.T) {
	gh := sessionEnv(t)
	first := mustInit(t, gh)
	os.Remove(os.Getenv("FAKE_LOG"))
	writeStatus(first["output_dir"], runStatus{State: "running"})
	again := mustInit(t, gh)
	if again["session"] != "reused" || again["session_id"] != first["session_id"] {
		t.Fatalf("first %v, again %v", first, again)
	}
	if calls := ghCalls(t); calls != "" {
		t.Errorf("recaptured a complete session:\n%s", calls)
	}
	os.Remove(filepath.Join(first["output_dir"], "pr-view.json"))
	if mustInit(t, gh)["session_id"] != first["session_id"] || !captured(first["output_dir"]) {
		t.Error("an incomplete capture was not redone in the same session")
	}
}

func TestInitStartsFreshWhenTheOldSessionIsUnusable(t *testing.T) {
	cases := map[string]func(state, out string){
		"done":        func(_, out string) { writeStatus(out, runStatus{State: "done"}) },
		"failed":      func(_, out string) { writeStatus(out, runStatus{State: "failed"}) },
		"stale":       func(state, _ string) { old := time.Now().Add(-stateMaxAge); os.Chtimes(state, old, old) },
		"bad id":      func(state, _ string) { os.WriteFile(state, []byte("SESSION_ID=../../etc\n"), 0o600) },
		"dir missing": func(_, out string) { os.RemoveAll(out) },
		"dir is file": func(_, out string) { os.RemoveAll(out); os.WriteFile(out, nil, 0o600) },
	}
	for name, spoil := range cases {
		t.Run(name, func(t *testing.T) {
			gh := sessionEnv(t)
			first := mustInit(t, gh)
			spoil(first["state"], first["output_dir"])
			again := mustInit(t, gh)
			if again["session"] != "new" || again["session_id"] == first["session_id"] {
				t.Errorf("first %v, again %v", first, again)
			}
		})
	}
}

func TestInitRefusesAStateFileItDoesNotOwn(t *testing.T) {
	gh := sessionEnv(t)
	state := sessionKey{pr: "7", digest: testURL}.statePath()
	check := func(what, want string) {
		t.Helper()
		if _, err := initSession(testURL, gh, "", time.Now()); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v", what, err)
		}
		if _, err := endSession(testURL); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("end %s: %v", what, err)
		}
	}

	os.Symlink(filepath.Join(stateRoot, "nowhere"), state)
	check("dangling symlink", "is a symlink")
	os.Remove(state)
	target := filepath.Join(stateRoot, "real")
	os.WriteFile(target, []byte("SESSION_ID=abcdef01\n"), 0o600)
	os.Symlink(target, state)
	check("symlink", "is a symlink")
	os.Remove(state)
	os.Mkdir(state, 0o700)
	check("directory", "not a regular file")
	os.Remove(state)

	os.WriteFile(state, nil, 0o600)
	old := getuid
	getuid = func() int { return old() + 1 }
	t.Cleanup(func() { getuid = old })
	check("foreign owner", "not you")
}

func TestInitOffline(t *testing.T) {
	sessionEnv(t)
	t.Setenv("RB_DIFF", "/in/pr.diff")
	t.Setenv("RB_PR_JSON", "/in/pr.json")
	t.Setenv("RB_PR_NUMBER", "42")
	t.Setenv("RB_OUT", "/out/findings.json")
	t.Setenv("RB_AGENT", "agent")
	t.Setenv("RB_HEAD", "abc")
	lines, err := initSession(testURL, filepath.Join(t.TempDir(), "no-gh"), "/repo", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	got := kv(lines)
	if got["mode"] != "offline" || got["pr_number"] != "42" || got["rb_diff"] != "/in/pr.diff" || got["rb_out"] != "/out/findings.json" ||
		got["rb_agent"] != "agent" || got["rb_head"] != "abc" || got["rb_pr_json"] != "/in/pr.json" {
		t.Errorf("lines = %v", got)
	}
	if v, ok := got["rb_base"]; !ok || v != "" {
		t.Errorf("rb_base should be present and empty: %v", got)
	}
	if _, ok := got["pr_url"]; ok {
		t.Error("offline printed a pr_url")
	}
	if !strings.HasPrefix(filepath.Base(got["state"]), "pr-review-42-") || captured(got["output_dir"]) {
		t.Errorf("state %s; offline must not capture", got["state"])
	}
	// The diff path keys the session, so another diff with the same number is
	// another session.
	t.Setenv("RB_DIFF", "/in/other.diff")
	if other, _ := initSession("", "", "", time.Now()); kv(other)["state"] == got["state"] {
		t.Error("two diffs shared a state file")
	}
	t.Setenv("RB_PR_NUMBER", "x")
	if _, err := initSession("", "", "", time.Now()); err == nil || !strings.Contains(err.Error(), "RB_PR_NUMBER") {
		t.Errorf("bad number: %v", err)
	}
}

func TestInitRejectsAMissingOrBadURL(t *testing.T) {
	gh := sessionEnv(t)
	for url, want := range map[string]string{
		"":                       "--pr-url is required",
		"https://github.com/o/r": "not a pull request URL",
		"--pull/1":               "not a pull request URL",
	} {
		if _, err := initSession(url, gh, "", time.Now()); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%q: %v", url, err)
		}
		if _, err := endSession(url); err == nil {
			t.Errorf("end %q: no error", url)
		}
	}
}

func TestInitReportsACaptureFailureAndRetriesIt(t *testing.T) {
	gh := sessionEnv(t)
	t.Setenv("FAKE_GH_FAIL", "HTTP 404")
	if _, err := initSession(testURL, gh, "", time.Now()); err == nil || !strings.Contains(err.Error(), "HTTP 404") {
		t.Fatalf("err = %v", err)
	}
	t.Setenv("FAKE_GH_FAIL", "")
	got := mustInit(t, gh)
	if got["session"] != "reused" || !captured(got["output_dir"]) {
		t.Errorf("retry: %v", got)
	}
}

func TestInitFailsWhenTheSessionCannotBeMade(t *testing.T) {
	gh := sessionEnv(t)
	stateRoot = filepath.Join(stateRoot, "absent")
	if _, err := initSession(testURL, gh, "", time.Now()); err == nil {
		t.Error("missing root: no error")
	}

	sessionEnv(t)
	old := randRead
	t.Cleanup(func() { randRead = old })
	randRead = func(b []byte) (int, error) { return 0, errors.New("no entropy") }
	if _, err := newSession("7"); err == nil || err.Error() != "no entropy" {
		t.Errorf("entropy: %v", err)
	}
	randRead = func(b []byte) (int, error) { copy(b, []byte{1, 2, 3, 4}); return 4, nil }
	os.Mkdir(sessionDir("7", "01020304"), 0o700)
	if _, err := newSession("7"); err == nil || !strings.Contains(err.Error(), "unique") {
		t.Errorf("collision: %v", err)
	}
}

func TestInitFailsWhenTheStateCannotBeWritten(t *testing.T) {
	gh := sessionEnv(t)
	state := sessionKey{pr: "7", digest: testURL}.statePath()
	os.Chmod(stateRoot, 0o500)
	t.Cleanup(func() { os.Chmod(stateRoot, 0o700) })
	if _, err := initSession(testURL, gh, "", time.Now()); err == nil {
		t.Errorf("read-only root: no error (state %s)", state)
	}
}

func TestCheckOwnedPassesThroughOtherErrors(t *testing.T) {
	f := filepath.Join(t.TempDir(), "file")
	os.WriteFile(f, nil, 0o600)
	if _, err := checkOwned(filepath.Join(f, "child")); err == nil {
		t.Error("expected ENOTDIR")
	}
	if len(readState(filepath.Join(f, "child"))) != 0 {
		t.Error("readState of a missing file")
	}
}

func TestWriteAtomicCleansUpOnFailure(t *testing.T) {
	dir := t.TempDir()
	if err := writeAtomic(filepath.Join(dir, "absent", "x"), nil, 0o600); err == nil {
		t.Error("missing dir: no error")
	}
	target := filepath.Join(dir, "target")
	os.Mkdir(target, 0o700)
	os.WriteFile(filepath.Join(target, "keep"), nil, 0o600)
	if err := writeAtomic(target, []byte("x"), 0o600); err == nil {
		t.Error("rename over a non-empty dir: no error")
	}
	if left, _ := filepath.Glob(filepath.Join(dir, ".tmp-*")); len(left) > 0 {
		t.Errorf("left %v", left)
	}
}

func TestCaptureFailsWhenItCannotWrite(t *testing.T) {
	gh := sessionEnv(t)
	if err := capturePR(gh, testURL, filepath.Join(t.TempDir(), "absent")); err == nil {
		t.Error("expected a write error")
	}
}

func TestEndRemovesOnlyTheState(t *testing.T) {
	gh := sessionEnv(t)
	got := mustInit(t, gh)
	line, err := endSession(testURL)
	if err != nil || line != "removed "+got["state"] {
		t.Fatalf("%q %v", line, err)
	}
	if _, err := os.Lstat(got["state"]); err == nil {
		t.Error("state survived")
	}
	if !captured(got["output_dir"]) {
		t.Error("end removed the session output")
	}
	if line, err := endSession(testURL); err != nil || !strings.HasPrefix(line, "no session state at ") {
		t.Errorf("second end: %q %v", line, err)
	}
	// A state path end cannot remove (its dir is read-only) is an error.
	mustInit(t, gh)
	os.Chmod(stateRoot, 0o500)
	t.Cleanup(func() { os.Chmod(stateRoot, 0o700) })
	if _, err := endSession(testURL); err == nil {
		t.Error("read-only root: no error")
	}
}

func TestSessionCLI(t *testing.T) {
	gh := sessionEnv(t)
	call := func(args ...string) (int, string, string) {
		var o, e bytes.Buffer
		code := cli(args, &o, &e)
		return code, o.String(), e.String()
	}
	if code, _, e := call("init", "--bogus"); code != 2 || !strings.Contains(e, "flag provided but not defined") {
		t.Errorf("bad flag: %d %q", code, e)
	}
	if code, _, e := call("init"); code != 1 || !strings.Contains(e, "--pr-url is required") {
		t.Errorf("no url: %d %q", code, e)
	}
	code, o, _ := call("init", "--pr-url", testURL, "--gh", gh)
	if code != 0 || !strings.HasPrefix(o, "mode=online\nsession=new\npr_number=7\n") {
		t.Errorf("init: %d %q", code, o)
	}
	if code, o, _ := call("end", "--pr-url", testURL); code != 0 || !strings.HasPrefix(o, "removed ") {
		t.Errorf("end: %d %q", code, o)
	}
	if code, _, e := call("end"); code != 1 || !strings.Contains(e, "error:") {
		t.Errorf("end without url: %d %q", code, e)
	}
}
