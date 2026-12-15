package main

// The pipeline is the only path from a pass's file to the posted review, so a
// finding it drops, renames or misfiles is lost silently. The cases that
// matter: every pass's file shape, a pass that wrote nothing, a coordinator
// that skipped ids or gave drops no evidence, a failed judge, and prompts that
// leak the PR description to the security lens or lose the offline line.

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"
)

const pr = "7"

const appDiff = "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,2 +1,3 @@\n def admin():\n+    check()\n     pass\n"

func newDir(t *testing.T) string {
	t.Helper()
	out := t.TempDir()
	put(t, out, "pr-view.json", map[string]any{"url": "https://github.com/o/r/pull/7", "title": "Add admin check",
		"body": "Guards the admin route.", "files": []any{map[string]any{"path": "src/app.py"}}})
	os.WriteFile(filepath.Join(out, "pr.diff"), []byte(appDiff), 0o644)
	return out
}

func put(t *testing.T, out, name string, doc any) {
	t.Helper()
	path := filepath.Join(out, name)
	os.MkdirAll(filepath.Dir(path), 0o755)
	b, _ := json.Marshal(doc)
	if err := os.WriteFile(path, b, 0o644); err != nil {
		t.Fatal(err)
	}
}

func get(t *testing.T, out, name string) map[string]any {
	t.Helper()
	m := asMap(readJSON(filepath.Join(out, name)))
	if m == nil {
		t.Fatalf("%s missing or not an object", name)
	}
	return m
}

func f(title string, extra ...any) map[string]any {
	m := map[string]any{"severity": "medium", "path": "src/app.py", "line": 3, "title": title,
		"body": title + " body", "suggestion": "fix " + title}
	for i := 0; i+1 < len(extra); i += 2 {
		m[extra[i].(string)] = extra[i+1]
	}
	return m
}

func findings(items ...map[string]any) map[string]any {
	list := make([]any, len(items))
	for i, it := range items {
		list[i] = it
	}
	return map[string]any{"findings": list}
}

func ids(cands []map[string]any, key string) []string {
	var out []string
	for _, c := range cands {
		if key == "title" {
			out = append(out, str(asMap(c["finding"])["title"]))
		} else {
			out = append(out, str(c[key]))
		}
	}
	return out
}

func TestPromptsAreWrittenWithPlaceholdersFilled(t *testing.T) {
	out := newDir(t)
	names, err := renderPrompts("", out, t.TempDir(), pr, false)
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"conventions", "coordinator", "docs-drift", "judge", "panelist-1-logic",
		"panelist-2-contracts", "panelist-3-reliability", "panelist-4-security", "panelist-5-tests", sharedPrompt}
	if !reflect.DeepEqual(names, want) {
		t.Fatalf("names = %v", names)
	}
	for _, n := range names {
		text, _ := readText(filepath.Join(out, "prompts", n+".md"))
		if strings.Contains(text, "{{") || strings.Contains(text, "Offline run") {
			t.Errorf("%s: unfilled placeholder or stray offline line", n)
		}
	}
	if _, err := os.Stat(filepath.Join(out, "panel")); err != nil {
		t.Error("panel dir not created")
	}
	coord, _ := readText(filepath.Join(out, "prompts", "coordinator.md"))
	if !strings.Contains(coord, "coordinator-7.json and nothing else") || strings.Contains(coord, "Reconcile only") {
		t.Error("coordinator prompt has a scope line or the wrong output file")
	}
}

func TestSecurityLensNeverSeesThePRDescription(t *testing.T) {
	out := newDir(t)
	renderPrompts("", out, t.TempDir(), pr, false)
	security, _ := readText(filepath.Join(out, "prompts", "panelist-4-security.md"))
	logic, _ := readText(filepath.Join(out, "prompts", "panelist-1-logic.md"))
	ctx := strings.SplitN(strings.SplitN(security, "## PR context", 2)[1], "## Output", 2)[0]
	if strings.Contains(ctx, "admin") || !strings.Contains(security, noContext) {
		t.Error("security lens saw the PR description")
	}
	if !strings.Contains(logic, "Guards the admin route.") || !strings.Contains(logic, filepath.Join(out, "panel", "logic.json")) {
		t.Error("logic lens lost its context or output file")
	}
}

func TestOfflineLineEndsEveryPrompt(t *testing.T) {
	out := newDir(t)
	names, _ := renderPrompts("", out, t.TempDir(), pr, true)
	for _, n := range names {
		text, _ := readText(filepath.Join(out, "prompts", n+".md"))
		lines := strings.Split(strings.TrimRight(text, "\n"), "\n")
		if !strings.Contains(lines[len(lines)-1], "use local tools and git only") {
			t.Errorf("%s: offline line not last", n)
		}
	}
}

func TestPromptsFailWithoutTemplates(t *testing.T) {
	if _, err := renderPrompts(t.TempDir(), newDir(t), t.TempDir(), pr, false); err == nil {
		t.Fatal("expected an error for a template directory without templates")
	}
}

func TestAnalysisCountsLanguagesByExtension(t *testing.T) {
	out := t.TempDir()
	os.WriteFile(filepath.Join(out, "pr.files"), []byte("a.go\nb.go\nc.py\nREADME.md\n\nd.TS\n"), 0o644)
	primary, err := writeAnalysis(out, pr)
	if err != nil || primary != "go" {
		t.Fatalf("primary = %q, %v", primary, err)
	}
	langs := asMap(get(t, out, "pr-analysis-7.json")["languages"])
	if got := strList(langs["detected"]); !reflect.DeepEqual(got, []string{"go", "python", "typescript"}) {
		t.Errorf("detected = %v", got)
	}
	empty := t.TempDir()
	if primary, _ := writeAnalysis(empty, pr); primary != "unknown" {
		t.Errorf("no files: primary = %q", primary)
	}
}

func TestCandidatesNumberEveryPassInSourceOrderAndTagLenses(t *testing.T) {
	out := newDir(t)
	put(t, out, "panel/logic.json", findings(f("b1"), f("b2")))
	put(t, out, "panel/contracts.json", findings())
	put(t, out, "panel/reliability.json", []any{f("r1")})
	put(t, out, "panel/security.json", findings())
	put(t, out, "panel/tests.json", findings(f("t1")))
	put(t, out, "ops-reliability-7.json", findings(f("o1"))) // no longer a pass
	put(t, out, "docs-drift-7.json", findings(f("d1", "fix", "update docs")))
	put(t, out, "conventions-7.json", findings(f("k1", "rule_source", "AGENTS.md:4")))
	counts, missing, floored, err := buildCandidates(out, pr)
	if err != nil {
		t.Fatal(err)
	}
	if line := candidatesLine(counts, missing, floored); line != "6 candidates (panel 4, docs-drift 1, conventions 1)" {
		t.Fatalf("line = %q", line)
	}
	cands := loadCandidates(out, pr)
	if got := ids(cands, "id"); !reflect.DeepEqual(got, []string{"c1", "c2", "c3", "c4", "c5", "c6"}) {
		t.Errorf("ids = %v", got)
	}
	if got := ids(cands, "source"); !reflect.DeepEqual(got, []string{"panel", "panel", "panel", "panel", "docs-drift", "conventions"}) {
		t.Errorf("sources = %v", got)
	}
	if lens := asMap(cands[2]["finding"])["lens"]; lens != "Reliability & Operations" {
		t.Errorf("lens = %v", lens)
	}
	panel := get(t, out, "panel-7.json")["findings"].([]any)
	if asMap(panel[0])["lens"] != "Logic & Edge Cases" {
		t.Error("panel file not lens-tagged")
	}
}

func TestConfidenceFloorDropsOnlyDoubtedPanelFindings(t *testing.T) {
	out := newDir(t)
	put(t, out, "panel/logic.json", findings(f("sure", "confidence", 0.9), f("edge", "confidence", 0.5),
		f("doubt", "confidence", 0.3), f("unstated"), f("garbled", "confidence", "high"), f("text", "confidence", "0.2")))
	put(t, out, "docs-drift-7.json", findings(f("d1", "confidence", 0.1)))
	counts, missing, floored, _ := buildCandidates(out, pr)
	line := candidatesLine(counts, missing, floored)
	if !strings.HasPrefix(line, "5 candidates (panel 4, docs-drift 1); 2 under confidence 0.5 dropped") {
		t.Fatalf("line = %q", line)
	}
	if got := ids(loadCandidates(out, pr), "title"); !reflect.DeepEqual(got, []string{"sure", "edge", "unstated", "garbled", "d1"}) {
		t.Errorf("titles = %v", got)
	}
}

func TestCandidatesNameMissingLensesAndIgnoreJunk(t *testing.T) {
	out := newDir(t)
	put(t, out, "panel/logic.json", map[string]any{"findings": []any{f("b1"), "junk"}})
	os.WriteFile(filepath.Join(out, "panel", "tests.json"), []byte("not json"), 0o644)
	put(t, out, "docs-drift-7.json", "not an object")
	counts, missing, floored, _ := buildCandidates(out, pr)
	want := "1 candidates (panel 1); missing lenses: Contracts & Callers, Reliability & Operations, Security & Trust Boundaries, Tests"
	if line := candidatesLine(counts, missing, floored); line != want {
		t.Fatalf("line = %q", line)
	}
}

func TestNoFindingsAnywhere(t *testing.T) {
	out := newDir(t)
	counts, missing, floored, _ := buildCandidates(out, pr)
	if line := candidatesLine(counts, missing, floored); !strings.HasPrefix(line, "0 candidates (none)") {
		t.Fatalf("line = %q", line)
	}
	if c := get(t, out, "candidates-7.json")["candidates"].([]any); len(c) != 0 {
		t.Error("expected an empty candidates list")
	}
}

func coordDir(t *testing.T) string {
	out := newDir(t)
	put(t, out, "panel/logic.json", findings(f("b0"), f("b1"), f("b2"), f("b3")))
	renderPrompts("", out, t.TempDir(), pr, true)
	buildCandidates(out, pr)
	return out
}

func check(t *testing.T, out string) (coordinatorStatus, []string, string) {
	t.Helper()
	s, ids, prompt, err := checkCoordinator("", out, pr)
	if err != nil {
		t.Fatal(err)
	}
	return s, ids, prompt
}

func TestCoordinatorMissingFile(t *testing.T) {
	if s, _, _ := check(t, coordDir(t)); s != coordMissing {
		t.Fatalf("status = %v", s)
	}
}

func TestCoordinatorAllAccounted(t *testing.T) {
	out := coordDir(t)
	put(t, out, "coordinator-7.json", map[string]any{"kept": []any{"c1", "c2"},
		"dropped": []any{map[string]any{"id": "c3"}, map[string]any{"id": "c4"}}})
	if s, ids, _ := check(t, out); s != coordDone || len(ids) != 0 {
		t.Fatalf("status = %v, ids = %v", s, ids)
	}
}

func TestCoordinatorRedispatchesForSkippedIdsThenMergesTheRestFile(t *testing.T) {
	out := coordDir(t)
	put(t, out, "coordinator-7.json", map[string]any{"kept": []any{"c1"}, "dropped": []any{}})
	s, ids, prompt := check(t, out)
	if s != coordDispatch || !reflect.DeepEqual(ids, []string{"c2", "c3", "c4"}) {
		t.Fatalf("status = %v, ids = %v", s, ids)
	}
	rest, _ := readText(prompt)
	for _, want := range []string{"Reconcile only candidates c2, c3, c4.", "coordinator-7-rest.json and nothing else", "Offline run:"} {
		if !strings.Contains(rest, want) {
			t.Errorf("rest prompt lacks %q", want)
		}
	}
	put(t, out, "coordinator-7-rest.json", map[string]any{"kept": []any{"c1", "c2"},
		"dropped": []any{map[string]any{"id": "c3", "reason": "speculative", "evidence": "x"}}})
	if s, ids, _ := check(t, out); s != coordDispatch || !reflect.DeepEqual(ids, []string{"c4"}) {
		t.Fatalf("second check: %v %v", s, ids)
	}
	if kept := strList(get(t, out, "coordinator-7.json")["kept"]); !reflect.DeepEqual(kept, []string{"c1", "c2"}) {
		t.Errorf("merged kept = %v", kept)
	}
	if _, err := os.Stat(filepath.Join(out, "coordinator-7-rest.json")); err == nil {
		t.Error("rest file not removed")
	}
	put(t, out, "coordinator-7-rest.json", map[string]any{"kept": []any{"c4"}})
	if s, ids, _ := check(t, out); s != coordDone || len(ids) != 0 {
		t.Fatalf("third check: %v %v", s, ids)
	}
}

func TestCoordinatorStopsAfterADispatchWithNoProgress(t *testing.T) {
	out := coordDir(t)
	put(t, out, "coordinator-7.json", map[string]any{"kept": []any{"c1"}})
	check(t, out)
	put(t, out, "coordinator-7-rest.json", map[string]any{"kept": []any{"c1"}})
	if s, ids, _ := check(t, out); s != coordDone || !reflect.DeepEqual(ids, []string{"c2", "c3", "c4"}) {
		t.Fatalf("%v %v", s, ids)
	}
}

func TestCoordinatorStopsAfterTheDispatchBudget(t *testing.T) {
	out := coordDir(t)
	put(t, out, "coordinator-7.json", map[string]any{"kept": []any{"c1"}})
	check(t, out)
	put(t, out, "coordinator-7-rest.json", map[string]any{"kept": []any{"c2"}})
	check(t, out)
	put(t, out, "coordinator-7-rest.json", map[string]any{"kept": []any{"c3"}})
	if s, ids, _ := check(t, out); s != coordDone || !reflect.DeepEqual(ids, []string{"c4"}) {
		t.Fatalf("%v %v", s, ids)
	}
}

func TestUnparseableRestFileCountsAsNoProgress(t *testing.T) {
	out := coordDir(t)
	put(t, out, "coordinator-7.json", map[string]any{"kept": []any{"c1"}})
	check(t, out)
	os.WriteFile(filepath.Join(out, "coordinator-7-rest.json"), []byte("{"), 0o644)
	if s, _, _ := check(t, out); s != coordDone {
		t.Fatalf("status = %v", s)
	}
}

func cands(n int) []map[string]any {
	var out []map[string]any
	for i := 1; i <= n; i++ {
		out = append(out, map[string]any{"id": "c" + string(rune('0'+i))})
	}
	return out
}

func keys(m map[string]bool) []string {
	var out []string
	for k := range m {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func TestFinalIDsKeepDropsWithoutReasonEvidenceOrKeptOriginal(t *testing.T) {
	var coord map[string]any
	json.Unmarshal([]byte(`{"kept":["c1","c9"],"dropped":[
		{"id":"c2","reason":"disproved","evidence":"a.py:1"},
		{"id":"c3","reason":"speculative"},
		{"id":"c4","reason":"duplicate","evidence":"same","duplicate_of":"c2"},
		{"id":"c5","reason":"duplicate","evidence":"same","duplicate_of":"c1"},
		"junk",{"id":"c1","reason":"disproved","evidence":"x"}]}`), &coord)
	keep, n := finalIDs(cands(6), coord, map[string]any{"restored": []any{"c2", "c5", "c1"}})
	if got := keys(keep); !reflect.DeepEqual(got, []string{"c1", "c2", "c3", "c4", "c5", "c6"}) {
		t.Errorf("keep = %v", got)
	}
	if n != (note{coordinator: "ok", kept: 4, dropped: 2, restd: 2}) {
		t.Errorf("note = %+v", n)
	}
}

func TestFailedCoordinatorKeepsEverything(t *testing.T) {
	keep, n := finalIDs(cands(6), nil, nil)
	if len(keep) != 6 || n.coordinator != "failed" {
		t.Fatalf("%v %+v", keep, n)
	}
}

func TestFailedJudgeLeavesDropsStanding(t *testing.T) {
	coord := map[string]any{"kept": []any{"c1"}, "dropped": []any{map[string]any{"id": "c2", "reason": "generic", "evidence": []any{"x"}}}}
	keep, n := finalIDs(cands(6), coord, nil)
	if keep["c2"] || !n.judgeFailed {
		t.Fatalf("%v %+v", keep, n)
	}
}

func payloadDir(t *testing.T, analysis any, coord, judge map[string]any) (map[string]any, string) {
	t.Helper()
	out := newDir(t)
	put(t, out, "panel/logic.json", findings(f("high one", "severity", "high", "confidence", 0.9, "dedupe_key", "k"), f("med one")))
	put(t, out, "panel/security.json", findings(f("blocked med", "decoration", "blocking")))
	put(t, out, "docs-drift-7.json", findings(f("stale doc", "fix", "edit README")))
	put(t, out, "conventions-7.json", findings(f("rule broken", "rule_source", "AGENTS.md:9")))
	if analysis == nil {
		analysis = map[string]any{"languages": map[string]any{"primary": "python", "detected": []any{"python"}}, "risk_class": []any{"ops"}}
	}
	put(t, out, "pr-analysis-7.json", analysis)
	buildCandidates(out, pr)
	if coord != nil {
		put(t, out, "coordinator-7.json", coord)
	}
	if judge != nil {
		put(t, out, "judge-7.json", judge)
	}
	payload, n, err := buildPayload(out, pr, "claude-sonnet-5-5")
	if err != nil {
		t.Fatal(err)
	}
	// Round-trip so the test reads what the formatter reads.
	b, _ := os.ReadFile(filepath.Join(out, "review-payload.json"))
	var onDisk map[string]any
	json.Unmarshal(b, &onDisk)
	return onDisk, payloadLine(payload, n)
}

func section(p map[string]any, i int) map[string]any { return asMap(p["sections"].([]any)[i]) }

func sectionFindings(p map[string]any, i int) []map[string]any {
	var out []map[string]any
	for _, x := range section(p, i)["findings"].([]any) {
		out = append(out, asMap(x))
	}
	return out
}

func TestPayloadSectionsCarrySurvivingFindingsUnchanged(t *testing.T) {
	p, line := payloadDir(t, nil,
		map[string]any{"kept": []any{"c1", "c3", "c4", "c5"}, "dropped": []any{map[string]any{"id": "c2", "reason": "generic", "evidence": "x"}}},
		map[string]any{"restored": []any{}})
	var titles []string
	for i := range p["sections"].([]any) {
		titles = append(titles, str(section(p, i)["title"]))
	}
	if !reflect.DeepEqual(titles, []string{"Change Analysis", "Code Review Results (5 Lenses)", "Documentation Check", "Repository Conventions"}) {
		t.Fatalf("titles = %v", titles)
	}
	panel := sectionFindings(p, 1)
	if len(panel) != 2 || panel[0]["title"] != "high one" || panel[1]["title"] != "blocked med" {
		t.Fatalf("panel = %v", panel)
	}
	for _, k := range internalFields {
		if _, ok := panel[0][k]; ok {
			t.Errorf("posted finding carries %s", k)
		}
	}
	body := str(section(p, 1)["body"])
	for _, want := range []string{"kept 4 of 5 candidates, dropped 1; judge (sonnet) restored 0", "Missing lenses: Contracts & Callers, Reliability & Operations, Tests"} {
		if !strings.Contains(body, want) {
			t.Errorf("panel body lacks %q: %s", want, body)
		}
	}
	if sectionFindings(p, 2)[0]["fix"] != "edit README" {
		t.Error("docs fix lost")
	}
	if !strings.HasSuffix(str(sectionFindings(p, 3)[0]["body"]), "Rule: `AGENTS.md:9`.") {
		t.Error("conventions rule not appended")
	}
	if section(p, 0)["body"] != "Languages: python. risk_class: ops." {
		t.Errorf("analysis body = %v", section(p, 0)["body"])
	}
	if p["recommendation"] != "REQUEST_CHANGES" {
		t.Error("expected REQUEST_CHANGES")
	}
	want := []any{"`src/app.py:3`: high one. fix high one", "`src/app.py:3`: blocked med. fix blocked med"}
	if !reflect.DeepEqual(p["required_actions"], want) {
		t.Errorf("required_actions = %v", p["required_actions"])
	}
	if len(p["optional_improvements"].([]any)) != 2 {
		t.Error("optional_improvements")
	}
	meta := asMap(p["review_metadata"])
	if meta["model"] != "claude-sonnet-5-5" || meta["tool_version"] == "" || meta["tool_version"] == "unknown" {
		t.Errorf("metadata = %v", meta)
	}
	if line != "REQUEST_CHANGES: 4 findings; coordinator ok, kept 4, dropped 1, judge restored 0" {
		t.Errorf("line = %q", line)
	}
}

func TestPayloadFailedCoordinatorKeepsAllAndSaysSo(t *testing.T) {
	p, line := payloadDir(t, nil, nil, nil)
	if !strings.Contains(str(section(p, 1)["body"]), "the coordinator failed, so all 5 candidates were kept") || !strings.Contains(line, "coordinator failed") {
		t.Fatalf("%v / %s", section(p, 1)["body"], line)
	}
}

func TestPayloadFailedJudgeIsNoted(t *testing.T) {
	var dropped []any
	for _, id := range []string{"c1", "c2", "c4", "c5"} {
		dropped = append(dropped, map[string]any{"id": id, "reason": "disproved", "evidence": "x"})
	}
	p, line := payloadDir(t, nil, map[string]any{"kept": []any{"c3"}, "dropped": dropped}, nil)
	if !strings.Contains(str(section(p, 1)["body"]), "The judge failed") || !strings.HasSuffix(line, "; judge failed") {
		t.Fatalf("%v / %s", section(p, 1)["body"], line)
	}
}

func TestPayloadRecommendationWithoutBlockingFindings(t *testing.T) {
	drop := func() map[string]any {
		var d []any
		for _, id := range []string{"c1", "c3", "c4", "c5"} {
			d = append(d, map[string]any{"id": id, "reason": "generic", "evidence": "x"})
		}
		return map[string]any{"kept": []any{"c2"}, "dropped": d}
	}
	p, _ := payloadDir(t, map[string]any{"security_sensitive": true}, drop(), map[string]any{"restored": []any{}})
	if p["recommendation"] != "COMMENT" || p["rationale"] != "Non-blocking findings; manual review required" {
		t.Errorf("%v %v", p["recommendation"], p["rationale"])
	}
	if section(p, 0)["body"] != "Languages: unknown. risk_class: none." {
		t.Errorf("analysis body = %v", section(p, 0)["body"])
	}
	p, _ = payloadDir(t, map[string]any{}, drop(), map[string]any{"restored": []any{}})
	if p["rationale"] != "Review completed - findings noted for consideration" {
		t.Errorf("rationale = %v", p["rationale"])
	}
}

func TestHelpers(t *testing.T) {
	cases := map[string]string{
		where(map[string]any{"file": "a.py"}):                       "`a.py`: ",
		where(map[string]any{}):                                     "",
		where(map[string]any{"path": "a.py", "line": 1234567.0}):    "`a.py:1234567`: ",
		where(map[string]any{"path": "a.py", "line": "9"}):          "`a.py:9`: ",
		remedy(map[string]any{"suggestion": " ", "remedy": "do x"}): "do x",
		remedy(map[string]any{}):                                    "",
		decoration(map[string]any{"severity": "critical"}):          "blocking",
		decoration(map[string]any{"severity": "low"}):               "non-blocking",
	}
	for got, want := range cases {
		if got != want {
			t.Errorf("got %q, want %q", got, want)
		}
	}
	if !nonEmpty(3.0) || nonEmpty(map[string]any{}) || nonEmpty(nil) {
		t.Error("nonEmpty")
	}
}

func TestWriteAnalysisPRFields(t *testing.T) {
	out := newDir(t)
	put(t, out, "pr-view.json", map[string]any{"headRefOid": "abc123", "baseRefName": "main", "headRefName": "feat-x"})
	if _, err := writeAnalysis(out, pr); err != nil {
		t.Fatal(err)
	}
	a := get(t, out, "pr-analysis-7.json")
	if a["head_sha"] != "abc123" || a["base_branch"] != "main" || a["head_branch"] != "feat-x" {
		t.Errorf("pr fields = %v %v %v", a["head_sha"], a["base_branch"], a["head_branch"])
	}

	bare := t.TempDir()
	if _, err := writeAnalysis(bare, pr); err != nil {
		t.Fatal(err)
	}
	a = get(t, bare, "pr-analysis-7.json")
	for _, k := range []string{"head_sha", "base_branch", "head_branch"} {
		if _, ok := a[k]; ok {
			t.Errorf("%s present without pr-view.json", k)
		}
	}
}

func TestFinalFindingsMatchPayload(t *testing.T) {
	drop := func(id string) map[string]any {
		return map[string]any{"id": id, "reason": "generic", "evidence": "x"}
	}
	cases := []struct {
		name         string
		coord, judge map[string]any
		empty        bool
	}{
		{"coordinator drops one, judge restores none",
			map[string]any{"kept": []any{"c1", "c3", "c4", "c5"}, "dropped": []any{drop("c2")}},
			map[string]any{"restored": []any{}}, false},
		{"coordinator drops two, judge restores one",
			map[string]any{"kept": []any{"c1", "c3", "c5"}, "dropped": []any{drop("c2"), drop("c4")}},
			map[string]any{"restored": []any{"c4"}}, false},
		{"coordinator file missing", nil, nil, false},
		{"zero candidates", nil, nil, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			out := newDir(t)
			if !tc.empty {
				put(t, out, "panel/logic.json", findings(f("high one", "severity", "high", "confidence", 0.9, "dedupe_key", "k"), f("med one")))
				put(t, out, "panel/security.json", findings(f("blocked med", "decoration", "blocking")))
				put(t, out, "docs-drift-7.json", findings(f("stale doc", "fix", "edit README")))
				put(t, out, "conventions-7.json", findings(f("rule broken", "rule_source", "AGENTS.md:9")))
			}
			buildCandidates(out, pr)
			if tc.coord != nil {
				put(t, out, "coordinator-7.json", tc.coord)
			}
			if tc.judge != nil {
				put(t, out, "judge-7.json", tc.judge)
			}
			if _, _, err := buildPayload(out, pr, "m"); err != nil {
				t.Fatal(err)
			}
			payload := get(t, out, "review-payload.json")
			want := map[string][]any{}
			for _, s := range payload["sections"].([]any) {
				for src, title := range sectionOf {
					if title == str(asMap(s)["title"]) {
						want[src], _ = asMap(s)["findings"].([]any)
					}
				}
			}
			total := 0
			for _, src := range sources {
				doc := get(t, out, filepath.Join("final", src+".json"))
				got, ok := doc["findings"].([]any)
				if !ok {
					t.Fatalf("final/%s.json findings is not an array: %v", src, doc)
				}
				if len(got) != len(want[src]) || (len(got) > 0 && !reflect.DeepEqual(got, want[src])) {
					t.Errorf("final/%s.json = %v, payload has %v", src, got, want[src])
				}
				total += len(got)
				for _, x := range got {
					for _, k := range internalFields {
						if _, ok := asMap(x)[k]; ok {
							t.Errorf("final/%s.json finding carries %s", src, k)
						}
					}
				}
			}
			if tc.empty && total != 0 {
				t.Errorf("expected no findings, got %d", total)
			}
			if !tc.empty && total == 0 {
				t.Error("expected findings")
			}
			if tc.name == "coordinator file missing" && total != 5 {
				t.Errorf("all candidates should be kept, got %d", total)
			}
		})
	}
}
