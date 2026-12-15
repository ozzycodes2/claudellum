package main

// Session setup and teardown for /review:review. A Claude Code session that
// is isolated in a worktree refuses any Bash call it cannot prove stays in the
// worktree: compound commands, $(...), redirection and pipes. So everything
// the skill used to do in shell before `start` and after the summary lives
// here, and the skill runs one plain command with literal arguments.

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

// stateRoot holds the state files and session output dirs. It is /tmp, not
// os.TempDir(): macOS gives each login its own $TMPDIR, and the passes'
// prompts name paths under /tmp.
var stateRoot = "/tmp"

// Seams for tests.
var (
	getuid   = os.Getuid
	randRead = rand.Read
)

// A state file older than this belongs to an abandoned review; start fresh.
const stateMaxAge = 180 * time.Minute

// prViewFields are the `gh pr view` fields the passes and the payload read.
const prViewFields = "number,title,url,body,baseRefName,headRefName,headRefOid,author,state,additions,deletions,files,commits"

var (
	prNumberRE = regexp.MustCompile(`pull/([0-9]+)`)
	digitsRE   = regexp.MustCompile(`^[0-9]+$`)
	sessionRE  = regexp.MustCompile(`^[0-9a-f]{8}$`)
)

// offlineEnv lists the ReviewBench variables init echoes back, so offline
// steps can pass them as literal arguments instead of expanding them.
var offlineEnv = []string{"RB_DIFF", "RB_PR_JSON", "RB_OUT", "RB_AGENT", "RB_HEAD", "RB_BASE"}

// sessionKey names one review target: the PR number, and the string whose
// checksum tells two PRs with the same number apart (the PR URL online, the
// RB_DIFF path offline).
type sessionKey struct {
	offline         bool
	pr, url, digest string
}

func resolveKey(prURL string) (sessionKey, error) {
	if os.Getenv("RB_DIFF") != "" && os.Getenv("RB_PR_JSON") != "" {
		n := os.Getenv("RB_PR_NUMBER")
		if !digitsRE.MatchString(n) {
			return sessionKey{}, fmt.Errorf("offline run: RB_PR_NUMBER %q is not a PR number", n)
		}
		return sessionKey{offline: true, pr: n, digest: os.Getenv("RB_DIFF")}, nil
	}
	if prURL == "" {
		return sessionKey{}, errors.New("--pr-url is required (ask the user for the PR URL)")
	}
	m := prNumberRE.FindStringSubmatch(prURL)
	if m == nil || strings.HasPrefix(prURL, "-") {
		return sessionKey{}, fmt.Errorf("%q is not a pull request URL", prURL)
	}
	return sessionKey{pr: m[1], url: prURL, digest: prURL}, nil
}

func (k sessionKey) statePath() string {
	sum := sha256.Sum256([]byte(k.digest))
	return filepath.Join(stateRoot, fmt.Sprintf("pr-review-%s-%s.env", k.pr, hex.EncodeToString(sum[:6])))
}

// checkOwned reports whether path exists, and refuses anything but a regular
// file owned by this user. Lstat, so a symlink is refused even when it
// dangles: /tmp is shared, and another user could plant one.
func checkOwned(path string) (bool, error) {
	fi, err := os.Lstat(path)
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	switch {
	case fi.Mode()&fs.ModeSymlink != 0:
		return true, fmt.Errorf("%s is a symlink; not using it", path)
	case !fi.Mode().IsRegular():
		return true, fmt.Errorf("%s is not a regular file; not using it", path)
	}
	if st, ok := fi.Sys().(*syscall.Stat_t); ok && int(st.Uid) != getuid() {
		return true, fmt.Errorf("%s is owned by uid %d, not you; not using it", path, st.Uid)
	}
	return true, nil
}

func readState(path string) map[string]string {
	vals := map[string]string{}
	b, err := os.ReadFile(path)
	if err != nil {
		return vals
	}
	for _, line := range strings.Split(string(b), "\n") {
		if k, v, ok := strings.Cut(line, "="); ok {
			vals[k] = v
		}
	}
	return vals
}

func sessionDir(pr, id string) string {
	return filepath.Join(stateRoot, fmt.Sprintf("pr-review-%s-%s", pr, id))
}

// reusable returns the session a fresh state file names, if that session's
// run has not finished. A finished run means a second review of the same PR,
// which gets its own session; an unfinished one means the orchestrator lost
// its context mid-review and should rejoin it.
func reusable(path, pr string, now time.Time) (id string, ok bool) {
	fi, err := os.Lstat(path)
	if err != nil || now.Sub(fi.ModTime()) >= stateMaxAge {
		return "", false
	}
	id = readState(path)["SESSION_ID"]
	if !sessionRE.MatchString(id) {
		return "", false
	}
	dir := sessionDir(pr, id)
	if di, err := os.Lstat(dir); err != nil || !di.IsDir() {
		return "", false
	}
	if st, ok := readStatus(dir); ok && (st.State == "done" || st.State == "failed") {
		return "", false
	}
	return id, true
}

// newSession makes a fresh output dir, mode 0700 because pass outputs can
// quote source the user may not want other local users to read.
func newSession(pr string) (string, error) {
	for range 5 {
		var b [4]byte
		if _, err := randRead(b[:]); err != nil {
			return "", err
		}
		id := hex.EncodeToString(b[:])
		err := os.Mkdir(sessionDir(pr, id), 0o700)
		if errors.Is(err, fs.ErrExist) {
			continue
		}
		if err != nil {
			return "", err
		}
		return id, os.Chmod(sessionDir(pr, id), 0o700)
	}
	return "", errors.New("could not create a unique session directory")
}

// writeAtomic writes data to a fresh temp file in dir and renames it over
// path, so a reader never sees half a file and a planted symlink at path is
// replaced rather than followed.
func writeAtomic(path string, data []byte, mode fs.FileMode) error {
	f, err := os.CreateTemp(filepath.Dir(path), ".tmp-"+filepath.Base(path)+"-*")
	if err != nil {
		return err
	}
	_, werr := f.Write(data)
	cerr := f.Close()
	if err = errors.Join(werr, cerr, os.Chmod(f.Name(), mode)); err == nil {
		err = os.Rename(f.Name(), path)
	}
	if err != nil {
		os.Remove(f.Name())
	}
	return err
}

// capturePR writes the three files every pass reads, from gh. They are
// captured once per session so parallel passes share one snapshot of the PR.
func capturePR(gh, url, out string) error {
	files := []struct {
		name string
		args []string
	}{
		{"pr.diff", []string{"pr", "diff", url}},
		{"pr.files", []string{"pr", "diff", url, "--name-only"}},
		{"pr-view.json", []string{"pr", "view", url, "--json", prViewFields}},
	}
	for _, f := range files {
		var stdout, stderr bytes.Buffer
		cmd := exec.Command(gh, f.args...)
		cmd.Stdout, cmd.Stderr = &stdout, &stderr
		if err := cmd.Run(); err != nil {
			return fmt.Errorf("gh %s: %v: %s", strings.Join(f.args, " "), err, strings.TrimSpace(stderr.String()))
		}
		if err := writeAtomic(filepath.Join(out, f.name), stdout.Bytes(), 0o644); err != nil {
			return err
		}
	}
	return nil
}

func captured(out string) bool {
	for _, name := range []string{"pr.diff", "pr.files", "pr-view.json"} {
		if _, err := os.Stat(filepath.Join(out, name)); err != nil {
			return false
		}
	}
	return true
}

// initSession joins the live review of this PR or starts a new one, captures
// the PR online, and returns the key=value lines later steps quote.
func initSession(prURL, gh, repo string, now time.Time) ([]string, error) {
	key, err := resolveKey(prURL)
	if err != nil {
		return nil, err
	}
	state := key.statePath()
	exists, err := checkOwned(state)
	if err != nil {
		return nil, err
	}
	id, reused := "", false
	if exists {
		id, reused = reusable(state, key.pr, now)
	}
	if !reused {
		if id, err = newSession(key.pr); err != nil {
			return nil, err
		}
		body := fmt.Sprintf("SESSION_ID=%s\nOUTPUT_DIR=%s\nPR_NUMBER=%s\n", id, sessionDir(key.pr, id), key.pr)
		if err = writeAtomic(state, []byte(body), 0o600); err != nil {
			return nil, err
		}
	}
	out := sessionDir(key.pr, id)
	if !key.offline && (!reused || !captured(out)) {
		if err = capturePR(gh, key.url, out); err != nil {
			return nil, err
		}
	}

	mode, how := "online", "new"
	if key.offline {
		mode = "offline"
	}
	if reused {
		how = "reused"
	}
	lines := []string{"mode=" + mode, "session=" + how, "pr_number=" + key.pr}
	if !key.offline {
		lines = append(lines, "pr_url="+key.url)
	}
	lines = append(lines, "session_id="+id, "output_dir="+out, "state="+state, "repo="+repo)
	if key.offline {
		for _, name := range offlineEnv {
			lines = append(lines, strings.ToLower(name)+"="+os.Getenv(name))
		}
	}
	return lines, nil
}

// endSession removes this PR's state file so the next review starts fresh.
// The output dir stays: it is the record of the run.
func endSession(prURL string) (string, error) {
	key, err := resolveKey(prURL)
	if err != nil {
		return "", err
	}
	state := key.statePath()
	exists, err := checkOwned(state)
	if err != nil {
		return "", err
	}
	if !exists {
		return "no session state at " + state, nil
	}
	if err := os.Remove(state); err != nil {
		return "", err
	}
	return "removed " + state, nil
}

func sessionCLI(cmd string, args []string, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet(cmd, flag.ContinueOnError)
	flags.SetOutput(stderr)
	prURL := flags.String("pr-url", "", "PR URL (online); offline, RB_DIFF/RB_PR_JSON/RB_PR_NUMBER name the PR")
	gh := flags.String("gh", envOr("REVIEW_GH", "gh"), "init: gh executable")
	if err := flags.Parse(args); err != nil {
		return 2
	}
	if cmd == "end" {
		line, err := endSession(*prURL)
		if err != nil {
			fmt.Fprintln(stderr, "error:", err)
			return 1
		}
		fmt.Fprintln(stdout, line)
		return 0
	}
	repo, _ := os.Getwd()
	lines, err := initSession(*prURL, *gh, repo, time.Now())
	if err != nil {
		fmt.Fprintln(stderr, "error:", err)
		return 1
	}
	fmt.Fprintln(stdout, strings.Join(lines, "\n"))
	return 0
}
