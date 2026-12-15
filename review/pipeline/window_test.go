package main

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// newFileDiff adds path with n lines; rendered whole, each line costs about
// a dozen characters of review context.
func newFileDiff(path string, n int) string {
	return fmt.Sprintf("diff --git a/%s b/%s\nnew file mode 100644\n--- /dev/null\n+++ b/%s\n@@ -0,0 +1,%d @@\n%s",
		path, path, path, n, strings.Repeat("+x = 1\n", n))
}

// bigFile renders to more than half a window, so no two share one.
const bigFile = 6000

func windowDir(t *testing.T, diff string) string {
	t.Helper()
	out := newDir(t)
	os.WriteFile(filepath.Join(out, "pr.diff"), []byte(diff), 0o644)
	if _, err := writeReviewDiff(out); err != nil {
		t.Fatal(err)
	}
	return out
}

func TestSmallPRIsOneWindow(t *testing.T) {
	wins, err := planWindows(windowDir(t, appDiff), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if len(wins) != 1 || wins[0].Total != 1 || strings.Join(wins[0].Files, " ") != "src/app.py" {
		t.Errorf("windows = %+v", wins)
	}
}

func TestPlanWindowsPacksWholeFilesAndSendsGeneratedToTheFirst(t *testing.T) {
	diff := newFileDiff("a.py", bigFile) + newFileDiff("b.py", 10) + newFileDiff("c.py", bigFile) +
		"diff --git a/go.sum b/go.sum\n--- a/go.sum\n+++ b/go.sum\n@@ -1 +1 @@\n-a\n+b\n"
	wins, err := planWindows(windowDir(t, diff), t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if len(wins) != 2 || strings.Join(wins[0].Files, " ") != "a.py b.py go.sum" || strings.Join(wins[1].Files, " ") != "c.py" ||
		wins[1].Index != 2 || wins[1].Total != 2 || wins[0].Overflow != nil {
		t.Errorf("windows = %+v", wins)
	}
}

func TestFilesPastTheWindowCapAreOverflowInTheLast(t *testing.T) {
	var diff string
	for i := 0; i < maxWindows+2; i++ {
		diff += newFileDiff(fmt.Sprintf("f%d.py", i), bigFile)
	}
	out := windowDir(t, diff)
	wins, err := planWindows(out, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	last := wins[len(wins)-1]
	if len(wins) != maxWindows || strings.Join(last.Overflow, " ") != "f6.py f7.py" || len(last.Files) != 3 {
		t.Fatalf("windows = %d, last = %+v", len(wins), last)
	}
	// The overflow files are named, not expanded, in that window's context.
	dirs, err := writeWindowDirs(out, wins)
	if err != nil {
		t.Fatal(err)
	}
	dir := dirs[len(dirs)-1]
	if _, err := writeReviewDiff(dir); err != nil {
		t.Fatal(err)
	}
	if err := writeReviewContext(dir, t.TempDir()); err != nil {
		t.Fatal(err)
	}
	ctx, _ := os.ReadFile(filepath.Join(dir, "review-context.xml"))
	if strings.Count(string(ctx), "<file ") != 1 || !strings.Contains(string(ctx), ">f6.py f7.py</not_expanded>") {
		t.Errorf("context names %d files; tail:\n%s", strings.Count(string(ctx), "<file "), ctx[len(ctx)-200:])
	}
}

func TestPlanWindowsNeedsTheDiffs(t *testing.T) {
	if _, err := planWindows(t.TempDir(), t.TempDir()); err == nil {
		t.Error("expected an error without review.diff")
	}
	out := t.TempDir()
	os.WriteFile(filepath.Join(out, "review.diff"), nil, 0o644)
	if _, err := planWindows(out, t.TempDir()); err == nil {
		t.Error("expected an error without pr.diff")
	}
	os.WriteFile(filepath.Join(out, "pr.diff"), nil, 0o644)
	if wins, err := planWindows(out, t.TempDir()); err != nil || len(wins) != 1 {
		t.Errorf("empty diff: %v %+v", err, wins)
	}
}

func TestOthersManifestNamesHunkScopesAndCapsTheList(t *testing.T) {
	diff := "diff --git a/a.go b/a.go\n--- a/a.go\n+++ b/a.go\n" +
		"@@ -1 +1 @@ func One()\n-a\n+b\n@@ -5 +5 @@\n-a\n+b\n@@ -9 +9 @@ func Two()\n+c\n" +
		"@@ -20 +21 @@ func Three()\n+c\n@@ -30 +32 @@ func Four()\n+c\n@@ -40 +43 @@ func Five()\n+c\n" +
		"diff --git a/mine.go b/mine.go\n--- a/mine.go\n+++ b/mine.go\n@@ -1 +1 @@\n-a\n+b\n"
	got := othersManifest(diff, map[string]bool{"mine.go": true})
	if got != "- a.go (+6/-2): func One(); func Two(); func Three(); func Four()" {
		t.Errorf("manifest = %q", got)
	}
	var many string
	for i := 0; i < maxOtherLines+3; i++ {
		many += fmt.Sprintf("diff --git a/f%d b/f%d\n--- a/f%d\n+++ b/f%d\n@@ -1 +1 @@\n-a\n+b\n", i, i, i, i)
	}
	lines := strings.Split(othersManifest(many, nil), "\n")
	if len(lines) != maxOtherLines+1 || lines[maxOtherLines] != "- and 3 more files" {
		t.Errorf("%d lines, last %q", len(lines), lines[len(lines)-1])
	}
}

func TestWindowDirsHoldTheirSliceOfTheDiff(t *testing.T) {
	diff := newFileDiff("a.py", 3) + newFileDiff("c.py", 3)
	out := windowDir(t, diff)
	wins := []windowDoc{{Index: 1, Total: 2, Files: []string{"a.py"}}, {Index: 2, Total: 2, Files: []string{"c.py"}}}
	dirs, err := writeWindowDirs(out, wins)
	if err != nil {
		t.Fatal(err)
	}
	w2, _ := os.ReadFile(filepath.Join(dirs[1], "window.diff"))
	files, _ := os.ReadFile(filepath.Join(dirs[1], "window.files"))
	full, _ := os.ReadFile(filepath.Join(dirs[1], "pr.diff"))
	doc := readWindow(dirs[1])
	if dirs[1] != filepath.Join(out, "windows", "w2") || string(w2) != newFileDiff("c.py", 3) || string(files) != "c.py\n" ||
		string(full) != diff || doc.Index != 2 || doc.Total != 2 || doc.Others != "- a.py (+3/-0)" {
		t.Errorf("w2: diff %q files %q doc %+v", w2, files, doc)
	}
	if _, err := os.Stat(filepath.Join(dirs[1], "pr-view.json")); err != nil {
		t.Error("pr-view.json not copied")
	}
	if _, err := writeWindowDirs(t.TempDir(), wins); err == nil {
		t.Error("expected an error without pr.diff")
	}
}

func TestWindowPromptsScopeTheLensesAndConventions(t *testing.T) {
	diff := newFileDiff("a.py", 3) + newFileDiff("c.py", 3)
	out := windowDir(t, diff)
	dirs, err := writeWindowDirs(out, []windowDoc{{Index: 1, Total: 2, Files: []string{"a.py"}}, {Index: 2, Total: 2, Files: []string{"c.py"}}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := renderPrompts("", dirs[1], t.TempDir(), pr, false); err != nil {
		t.Fatal(err)
	}
	panel, _ := promptText(dirs[1], sharedPrompt)
	if !strings.Contains(panel, "this is window 2 of 2, and it covers 1 of the changed files") ||
		!strings.Contains(panel, "## Changed in other windows") || !strings.Contains(panel, "- a.py (+3/-0)") ||
		!strings.Contains(panel, `<file path="c.py" status="new">`) || strings.Contains(panel, `<file path="a.py"`) {
		t.Errorf("panel prompt:\n%s", panel)
	}
	conv, _ := promptText(dirs[1], "conventions")
	if !strings.Contains(conv, filepath.Join(dirs[1], "window.diff")) || !strings.Contains(conv, "window 2 of 2") {
		t.Errorf("conventions prompt:\n%s", conv)
	}
}

func TestOutsideWindowMatchesOnlyChangedFilesAnotherWindowOwns(t *testing.T) {
	out := windowDir(t, newFileDiff("a.py", 3)+newFileDiff("c.py", 3))
	if outsideWindow(out)(finding{"path": "c.py"}) {
		t.Error("a single window owns everything")
	}
	put(t, out, "window.json", windowDoc{Index: 1, Total: 2, Files: []string{"a.py"}})
	outside := outsideWindow(out)
	for path, want := range map[string]bool{"c.py": true, "a.py": false, "lib/util.py": false, "": false} {
		if got := outside(finding{"path": path}); got != want {
			t.Errorf("outside(%q) = %v", path, got)
		}
	}
}

func TestWindowCandidatesDropFindingsAnchoredInOtherWindows(t *testing.T) {
	out := windowDir(t, newFileDiff("a.py", 3)+newFileDiff("c.py", 3))
	put(t, out, "window.json", windowDoc{Index: 1, Total: 2, Files: []string{"a.py"}})
	put(t, out, "panel/logic.json", findings(f("mine", "path", "a.py"), f("theirs", "path", "c.py"), f("caller", "path", "lib.py")))
	put(t, out, "conventions-"+pr+".json", findings(f("conv theirs", "path", "c.py"), f("conv mine", "path", "a.py")))
	put(t, out, "docs-drift-"+pr+".json", findings(f("docs", "path", "c.py")))
	if _, _, _, err := buildCandidates(out, pr); err != nil {
		t.Fatal(err)
	}
	got := strings.Join(ids(loadCandidates(out, pr), "title"), ",")
	if got != "mine,caller,docs,conv mine" || get(t, out, "candidates-"+pr+".json")["outside_window"] != 2.0 {
		t.Errorf("candidates = %s, doc = %v", got, get(t, out, "candidates-"+pr+".json"))
	}
}

func cand(id, source string, fd map[string]any) map[string]any {
	return map[string]any{"id": id, "source": source, "finding": fd}
}

func TestMergeWindowsRenumbersAndDedupesAcrossWindows(t *testing.T) {
	out := newDir(t)
	w1, w2 := filepath.Join(out, "windows", "w1"), filepath.Join(out, "windows", "w2")
	put(t, w1, "window.json", windowDoc{Index: 1, Total: 2, Files: []string{"a.py"}})
	put(t, w2, "window.json", windowDoc{Index: 2, Total: 2, Files: []string{"c.py"}})
	shared := f("shared caller bug", "path", "lib.py", "dedupe_key", "Null caller")
	put(t, w1, "candidates-"+pr+".json", map[string]any{"candidates": []any{
		cand("c1", "panel", f("a1", "path", "a.py")), cand("c2", "panel", shared), cand("c3", "docs-drift", f("d"))}})
	put(t, w1, "coordinator-"+pr+".json", map[string]any{"kept": []any{"c1", "c2"},
		"dropped": []any{map[string]any{"id": "c3", "reason": "duplicate", "duplicate_of": "c1", "evidence": "same"}}})
	put(t, w1, "judge-"+pr+".json", map[string]any{"restored": []any{}})
	// w2's coordinator failed, so all its candidates stand; its copy of the
	// shared finding goes as a duplicate of w1's.
	put(t, w2, "candidates-"+pr+".json", map[string]any{"candidates": []any{
		cand("c1", "panel", f("c1", "path", "c.py")), cand("c2", "panel", f("Shared caller bug", "path", "LIB.py", "dedupe_key", "null caller "))}})
	for _, l := range lenses {
		put(t, w1, "panel/"+l.slug+".json", findings(f("p1-"+l.slug)))
		if l.slug != "tests" {
			put(t, w2, "panel/"+l.slug+".json", findings(f("p2-"+l.slug)))
		}
	}
	if err := mergeWindows(out, pr, []string{w1, w2}); err != nil {
		t.Fatal(err)
	}
	cs := loadCandidates(out, pr)
	if got := strings.Join(ids(cs, "id"), " "); got != "c1 c2 c3 c4 c5" || cs[3]["window"] != 2.0 || str(asMap(cs[3]["finding"])["title"]) != "c1" {
		t.Errorf("candidates = %s / %v", got, cs[3])
	}
	coord := get(t, out, "coordinator-"+pr+".json")
	if got := fmt.Sprint(coord["kept"]); got != "[c1 c2 c4]" {
		t.Errorf("kept = %s", got)
	}
	dropped := drops(coord)
	if len(dropped) != 2 || dropped[0]["duplicate_of"] != "c1" || dropped[1]["id"] != "c5" || dropped[1]["duplicate_of"] != "c2" ||
		!strings.Contains(str(dropped[1]["evidence"]), "window 2") {
		t.Errorf("dropped = %v", dropped)
	}
	if logic := get(t, out, "panel/logic.json"); len(findingsOf(logic)) != 2 {
		t.Errorf("merged logic panel = %v", logic)
	}
	if readJSON(panelFile(out, "tests")) != nil {
		t.Error("a lens missing from a window should stay missing")
	}
	keep, _ := finalIDs(cs, coord, get(t, out, "judge-"+pr+".json"))
	if got := strings.Join(keys(keep), " "); got != "c1 c2 c4" {
		t.Errorf("final = %s", got)
	}
}

func TestMergeWindowsRemapsTheJudgeAndDedupesRestoredFindings(t *testing.T) {
	out := newDir(t)
	var dirs []string
	for k := 1; k <= 2; k++ {
		dir := filepath.Join(out, "windows", fmt.Sprintf("w%d", k))
		put(t, dir, "window.json", windowDoc{Index: k, Total: 2, Files: []string{fmt.Sprintf("w%d.py", k)}})
		put(t, dir, "candidates-"+pr+".json", map[string]any{"candidates": []any{
			cand("c1", "panel", f("own", "path", fmt.Sprintf("w%d.py", k))), cand("c2", "panel", f("same", "path", "lib.py"))}})
		put(t, dir, "coordinator-"+pr+".json", map[string]any{"kept": []any{"c1", "ghost"},
			"dropped": []any{map[string]any{"id": "c2", "reason": "disproved", "evidence": "lib.py:3"}, map[string]any{"id": "ghost"}}})
		put(t, dir, "judge-"+pr+".json", map[string]any{"restored": []any{"c2", "ghost"}})
		dirs = append(dirs, dir)
	}
	if err := mergeWindows(out, pr, dirs); err != nil {
		t.Fatal(err)
	}
	coord, judge := get(t, out, "coordinator-"+pr+".json"), get(t, out, "judge-"+pr+".json")
	// w1's restored c2 becomes kept, so w2's copy of it stays dropped.
	if fmt.Sprint(coord["kept"]) != "[c1 c2 c3]" || fmt.Sprint(judge["restored"]) != "[]" {
		t.Errorf("coord = %v, judge = %v", coord, judge)
	}
	keep, _ := finalIDs(loadCandidates(out, pr), coord, judge)
	if got := strings.Join(keys(keep), " "); got != "c1 c2 c3" {
		t.Errorf("final = %s", got)
	}
	blocker := filepath.Join(out, "file")
	os.WriteFile(blocker, nil, 0o644)
	if err := mergeWindows(filepath.Join(blocker, "out"), pr, nil); err == nil {
		t.Error("expected a write error")
	}
}

func TestPayloadNamesTheWindows(t *testing.T) {
	out := newDir(t)
	put(t, out, "windows.json", map[string]any{"total": 3})
	put(t, out, "candidates-"+pr+".json", map[string]any{"candidates": []any{cand("c1", "panel", f("x"))}})
	put(t, out, "coordinator-"+pr+".json", map[string]any{"kept": []any{"c1"}, "dropped": []any{}})
	payload, _, err := buildPayload(out, pr, "m")
	if err != nil {
		t.Fatal(err)
	}
	var bodies []string
	for _, s := range payload["sections"].([]map[string]any) {
		bodies = append(bodies, str(s["body"]))
	}
	if !strings.Contains(strings.Join(bodies, "\n"), fmt.Sprintf("Panel: %d sonnet lenses over 3 windows of the changed files;", len(lenses))) {
		t.Errorf("sections:\n%s", strings.Join(bodies, "\n"))
	}
}

func TestOrStr(t *testing.T) {
	if orStr("", "b") != "b" || orStr("a", "b") != "a" {
		t.Error("orStr")
	}
}
