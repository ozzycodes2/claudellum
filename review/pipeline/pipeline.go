package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
)

type finding = map[string]any

const offlineLine = "Offline run: no network. Never call gh, gh api, git fetch, WebFetch or WebSearch, " +
	"install packages, run dependency audits, or run semgrep --config=auto (it downloads " +
	"rules). The PR inputs are already in %s; use local tools and git only."

type lens struct {
	slug, name  string
	seesContext bool
}

var lenses = []lens{
	{"logic", "Logic & Edge Cases", true},
	{"contracts", "Contracts & Callers", true},
	{"reliability", "Reliability & Operations", true},
	{"security", "Security & Trust Boundaries", false},
	{"tests", "Tests", true},
}

const noContext = "You have intentionally not been given the PR title or description. Do not seek them."

// sharedPrompt is the part of the lens prompt every lens gets: the
// instructions and the inlined code. It goes in the system prompt, which the
// API caches at its end, so lenses 2-5 read it from lens 1's cache entry; a
// prefix inside one user message is not a cache boundary.
const sharedPrompt = "panelist-shared"

const (
	windowScope   = "It covers every changed file."
	windowedScope = "The PR is reviewed in windows of whole files; this is window %d of %d, and it covers %d of the changed files. Review every file in it."
	othersSection = "\n\n## Changed in other windows\nThese files changed too and are reviewed in their own windows. Open one to trace an interaction with this window's code, but anchor every finding in a file of this window: a finding anchored in one of these is dropped, since its own window reports it.\n%s"
)

var sources = []string{"panel", "docs-drift", "conventions"}

var sectionOf = map[string]string{
	"panel":       fmt.Sprintf("Code Review Results (%d Lenses)", len(lenses)),
	"docs-drift":  "Documentation Check",
	"conventions": "Repository Conventions",
}

var severityRank = map[string]int{"critical": 0, "high": 1, "medium": 2, "low": 3}

const (
	minConfidence            = 0.5
	maxCoordinatorDispatches = 2
)

// Panel-only fields that steer the coordinator and are not posted.
var internalFields = []string{"lens", "confidence", "dedupe_key"}

const docsPrompt = `Invoke Skill "review:docs-drift" with args "%s %s".
Include light DX fold (ADR/runbook/caller migration) per that skill.
Write %s/docs-drift-%s.json. One-line summary.`

const restScope = "Reconcile only candidates %s. Every other candidate was already reconciled; " +
	"read them to find duplicates, and give a kept one as `duplicate_of`, but do " +
	"not list them in `kept` or `dropped`."

// languageOf maps a file extension to the language the Change Analysis
// section reports. Unlisted extensions are not counted.
var languageOf = map[string]string{
	".go": "go", ".py": "python", ".rs": "rust", ".java": "java", ".kt": "kotlin",
	".kts": "kotlin", ".scala": "scala", ".swift": "swift", ".m": "objective-c",
	".c": "c", ".h": "c", ".cc": "c++", ".cpp": "c++", ".hpp": "c++", ".cs": "c#",
	".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
	".ts": "typescript", ".tsx": "typescript", ".rb": "ruby", ".php": "php",
	".ex": "elixir", ".exs": "elixir", ".erl": "erlang", ".hs": "haskell",
	".dart": "dart", ".lua": "lua", ".r": "r", ".sql": "sql", ".sh": "shell",
	".bash": "shell", ".tf": "terraform", ".vue": "vue", ".svelte": "svelte",
	".zig": "zig", ".clj": "clojure", ".ml": "ocaml", ".fs": "f#",
}

func readJSON(path string) any {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var v any
	if json.Unmarshal(b, &v) != nil {
		return nil
	}
	return v
}

func writeJSON(path string, v any) error {
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(b, '\n'), 0o644)
}

func asMap(v any) map[string]any {
	m, _ := v.(map[string]any)
	return m
}

func str(v any) string {
	s, _ := v.(string)
	return s
}

// fill substitutes in one pass, so a value (inlined PR code) is never
// scanned for placeholders.
func fill(template string, values map[string]string) string {
	var pairs []string
	for k, v := range values {
		pairs = append(pairs, "{{"+k+"}}", v)
	}
	return strings.NewReplacer(pairs...).Replace(template)
}

func findingsOf(doc any) []finding {
	var items []any
	switch d := doc.(type) {
	case []any:
		items = d
	case map[string]any:
		items, _ = d["findings"].([]any)
	}
	var out []finding
	for _, it := range items {
		if f, ok := it.(map[string]any); ok {
			out = append(out, f)
		}
	}
	return out
}

func prView(out string) map[string]any {
	if m := asMap(readJSON(filepath.Join(out, "pr-view.json"))); m != nil {
		return m
	}
	return map[string]any{}
}

func panelFile(out, slug string) string {
	return filepath.Join(out, "panel", slug+".json")
}

func readText(path string) (string, error) {
	b, err := os.ReadFile(path)
	return string(b), err
}

// --- prompts -----------------------------------------------------------------

// renderPrompts writes every pass prompt to out/prompts and returns their
// names. repo is the PR head checkout the review context is read from; assets
// is a template directory, or empty for the embedded templates.
func renderPrompts(assets, out, repo, pr string, offline bool) ([]string, error) {
	prompts := filepath.Join(out, "prompts")
	if err := os.MkdirAll(prompts, 0o755); err != nil {
		return nil, err
	}
	if err := os.MkdirAll(filepath.Join(out, "panel"), 0o755); err != nil {
		return nil, err
	}
	read := func(rel string) (string, error) { return readAsset(assets, rel) }
	view := prView(out)
	url := str(view["url"])
	context := strings.TrimSpace(fmt.Sprintf("Title: %s\n\n%s", str(view["title"]), str(view["body"])))
	suffix := ""
	if offline {
		suffix = "\n\n" + fmt.Sprintf(offlineLine, out) + "\n"
	}
	panelist, err := read("prompts/panelist.md")
	if err != nil {
		return nil, err
	}
	shared, err := read("prompts/panelist-shared.md")
	if err != nil {
		return nil, err
	}
	anti, err := read("references/anti-patterns.md")
	if err != nil {
		return nil, err
	}
	generated, err := writeReviewDiff(out)
	if err != nil {
		return nil, err
	}
	if generated != "" {
		generated = " " + generated
	}
	if err := writeReviewContext(out, repo); err != nil {
		return nil, err
	}
	reviewContext, err := readText(filepath.Join(out, "review-context.xml"))
	if err != nil {
		return nil, err
	}
	win := readWindow(out)
	scope, others := windowScope, ""
	diffFile, filesFile, convScope := filepath.Join(out, "pr.diff"), filepath.Join(out, "pr.files"), ""
	if win.Total > 1 {
		scope = fmt.Sprintf(windowedScope, win.Index, win.Total, len(win.Files))
		others = fmt.Sprintf(othersSection, win.Others)
		diffFile, filesFile = filepath.Join(out, "window.diff"), filepath.Join(out, "window.files")
		convScope = fmt.Sprintf(" This review covers window %d of %d of the PR; check only these files.", win.Index, win.Total)
	}
	written := map[string]string{sharedPrompt: fill(shared, map[string]string{
		"ANTI_PATTERNS": strings.TrimSpace(anti), "OUTPUT_DIR": out, "GENERATED": generated,
		"WINDOW_SCOPE": scope, "REVIEW_CONTEXT": strings.TrimSpace(reviewContext), "OTHER_FILES": others,
	})}
	for i, l := range lenses {
		procedure, err := read("prompts/lens-" + l.slug + ".md")
		if err != nil {
			return nil, err
		}
		ctx := noContext
		if l.seesContext {
			ctx = context
		}
		written[fmt.Sprintf("panelist-%d-%s", i+1, l.slug)] = fill(panelist, map[string]string{
			"LENS_NAME": l.name, "LENS_PROCEDURE": strings.TrimSpace(procedure),
			"PR_CONTEXT": ctx, "OUT_FILE": panelFile(out, l.slug),
		})
	}
	conventions, err := read("prompts/conventions.md")
	if err != nil {
		return nil, err
	}
	rules, err := read("references/conventions.md")
	if err != nil {
		return nil, err
	}
	written["conventions"] = fill(conventions, map[string]string{
		"CONVENTIONS": strings.TrimSpace(rules), "OUTPUT_DIR": out, "PR_NUMBER": pr,
		"DIFF_FILE": diffFile, "FILES_FILE": filesFile, "WINDOW_SCOPE": convScope})
	if written["coordinator"], err = coordinatorPrompt(assets, out, pr, "coordinator-"+pr+".json", ""); err != nil {
		return nil, err
	}
	judge, err := read("prompts/judge.md")
	if err != nil {
		return nil, err
	}
	written["judge"] = fill(judge, map[string]string{"OUTPUT_DIR": out, "PR_NUMBER": pr})
	written["docs-drift"] = fmt.Sprintf(docsPrompt, url, out, out, pr)
	var names []string
	for name, text := range written {
		body := strings.TrimRight(text, " \n") + "\n" + suffix
		if err := os.WriteFile(filepath.Join(prompts, name+".md"), []byte(body), 0o644); err != nil {
			return nil, err
		}
		names = append(names, name)
	}
	sort.Strings(names)
	return names, nil
}

func coordinatorPrompt(assets, out, pr, file, scope string) (string, error) {
	tmpl, err := readAsset(assets, "prompts/coordinator.md")
	if err != nil {
		return "", err
	}
	text := fill(tmpl, map[string]string{"OUTPUT_DIR": out, "PR_NUMBER": pr, "COORDINATOR_FILE": file})
	if scope != "" {
		scope += "\n\n"
	}
	return strings.Replace(text, "{{SCOPE}}\n\n", scope, 1), nil
}

// --- analysis ----------------------------------------------------------------

// writeAnalysis records the changed files' languages in pr-analysis-N.json,
// the input the Change Analysis section and the findings ledger read. No
// model pass produces it: nothing routes on it any more.
func writeAnalysis(out, pr string) (string, error) {
	b, _ := os.ReadFile(filepath.Join(out, "pr.files"))
	count := map[string]int{}
	for _, line := range strings.Split(string(b), "\n") {
		if lang, ok := languageOf[strings.ToLower(filepath.Ext(strings.TrimSpace(line)))]; ok {
			count[lang]++
		}
	}
	detected := make([]string, 0, len(count))
	for lang := range count {
		detected = append(detected, lang)
	}
	sort.Slice(detected, func(i, j int) bool {
		if count[detected[i]] != count[detected[j]] {
			return count[detected[i]] > count[detected[j]]
		}
		return detected[i] < detected[j]
	})
	primary := "unknown"
	if len(detected) > 0 {
		primary = detected[0]
	}
	doc := map[string]any{
		"pr_number": pr, "source": "file extensions",
		"languages":  map[string]any{"primary": primary, "detected": detected},
		"risk_class": []string{},
	}
	view := prView(out)
	for key, field := range map[string]string{"head_sha": "headRefOid", "base_branch": "baseRefName", "head_branch": "headRefName"} {
		if v := str(view[field]); v != "" {
			doc[key] = v
		}
	}
	return primary, writeJSON(filepath.Join(out, "pr-analysis-"+pr+".json"), doc)
}

// --- candidates --------------------------------------------------------------

// belowFloor reports a panel finding whose stated confidence is under the
// floor. A missing or unparseable confidence keeps the finding: the floor
// drops only what the panelist itself doubted.
func belowFloor(f finding) bool {
	switch c := f["confidence"].(type) {
	case float64:
		return c < minConfidence
	case string:
		if v, err := strconv.ParseFloat(c, 64); err == nil {
			return v < minConfidence
		}
	}
	return false
}

type sourceCount struct {
	source string
	n      int
}

// buildCandidates writes panel-N.json and candidates-N.json. In a window,
// panel and conventions findings anchored in another window's files are
// dropped; docs drift runs once per PR, so its findings stay.
func buildCandidates(out, pr string) (counts []sourceCount, missing []string, floored int, err error) {
	outside, elsewhere := outsideWindow(out), 0
	var panel []finding
	for _, l := range lenses {
		doc := readJSON(panelFile(out, l.slug))
		if doc == nil {
			missing = append(missing, l.name)
			continue
		}
		for _, f := range findingsOf(doc) {
			if belowFloor(f) {
				floored++
				continue
			}
			if outside(f) {
				elsewhere++
				continue
			}
			tagged := finding{"lens": l.name}
			for k, v := range f {
				tagged[k] = v
			}
			panel = append(panel, tagged)
		}
	}
	if panel == nil {
		panel = []finding{}
	}
	if err = writeJSON(filepath.Join(out, "panel-"+pr+".json"), map[string]any{"findings": panel}); err != nil {
		return
	}
	candidates := []map[string]any{}
	for _, source := range sources {
		found := panel
		if source != "panel" {
			found = nil
			for _, f := range findingsOf(readJSON(filepath.Join(out, source+"-"+pr+".json"))) {
				if source == "conventions" && outside(f) {
					elsewhere++
					continue
				}
				found = append(found, f)
			}
		}
		for _, f := range found {
			candidates = append(candidates, map[string]any{
				"id": fmt.Sprintf("c%d", len(candidates)+1), "source": source, "finding": f})
		}
		if len(found) > 0 {
			counts = append(counts, sourceCount{source, len(found)})
		}
	}
	doc := map[string]any{"candidates": candidates}
	if elsewhere > 0 {
		doc["outside_window"] = elsewhere
	}
	err = writeJSON(filepath.Join(out, "candidates-"+pr+".json"), doc)
	return
}

func candidatesLine(counts []sourceCount, missing []string, floored int) string {
	total := 0
	var parts []string
	for _, c := range counts {
		total += c.n
		parts = append(parts, fmt.Sprintf("%s %d", c.source, c.n))
	}
	detail := strings.Join(parts, ", ")
	if detail == "" {
		detail = "none"
	}
	line := fmt.Sprintf("%d candidates (%s)", total, detail)
	if floored > 0 {
		line += fmt.Sprintf("; %d under confidence %g dropped", floored, minConfidence)
	}
	if len(missing) > 0 {
		line += "; missing lenses: " + strings.Join(missing, ", ")
	}
	return line
}

func loadCandidates(out, pr string) []map[string]any {
	var cands []map[string]any
	items, _ := asMap(readJSON(filepath.Join(out, "candidates-"+pr+".json")))["candidates"].([]any)
	for _, it := range items {
		if c := asMap(it); c != nil {
			cands = append(cands, c)
		}
	}
	return cands
}

// --- coordinator -------------------------------------------------------------

func strList(v any) []string {
	items, _ := v.([]any)
	var out []string
	for _, it := range items {
		if s, ok := it.(string); ok {
			out = append(out, s)
		}
	}
	return out
}

func drops(coord map[string]any) []map[string]any {
	items, _ := coord["dropped"].([]any)
	var out []map[string]any
	for _, it := range items {
		if d := asMap(it); d != nil {
			out = append(out, d)
		}
	}
	return out
}

func accounted(coord map[string]any) map[string]bool {
	ids := map[string]bool{}
	for _, id := range strList(coord["kept"]) {
		ids[id] = true
	}
	for _, d := range drops(coord) {
		ids[str(d["id"])] = true
	}
	return ids
}

type coordinatorStatus int

const (
	coordMissing coordinatorStatus = iota
	coordDone
	coordDispatch
)

// checkCoordinator merges a re-dispatch's rest file into the coordinator file
// and says whether another dispatch is needed. It returns the ids still
// unaccounted and, for coordDispatch, the prompt to dispatch.
func checkCoordinator(assets, out, pr string) (coordinatorStatus, []string, string, error) {
	mainPath := filepath.Join(out, "coordinator-"+pr+".json")
	coord := asMap(readJSON(mainPath))
	if coord == nil {
		return coordMissing, nil, "", nil
	}
	statePath := filepath.Join(out, "prompts", "coordinator-state.json")
	dispatches := 0
	if st := asMap(readJSON(statePath)); st != nil {
		if n, ok := st["dispatches"].(float64); ok {
			dispatches = int(n)
		}
	}
	restPath := filepath.Join(out, "coordinator-"+pr+"-rest.json")
	progress := true
	if _, err := os.Stat(restPath); err == nil {
		before := accounted(coord)
		if rest := asMap(readJSON(restPath)); rest != nil {
			kept, _ := coord["kept"].([]any)
			for _, id := range strList(rest["kept"]) {
				if !before[id] {
					kept = append(kept, id)
				}
			}
			dropped, _ := coord["dropped"].([]any)
			for _, d := range drops(rest) {
				if !before[str(d["id"])] {
					dropped = append(dropped, d)
				}
			}
			coord["kept"], coord["dropped"] = orEmpty(kept), orEmpty(dropped)
			if err := writeJSON(mainPath, coord); err != nil {
				return coordMissing, nil, "", err
			}
		}
		progress = len(accounted(coord)) != len(before)
		os.Remove(restPath)
	}
	seen := accounted(coord)
	var missing []string
	for _, c := range loadCandidates(out, pr) {
		if id := str(c["id"]); !seen[id] {
			missing = append(missing, id)
		}
	}
	if len(missing) == 0 || !progress || dispatches >= maxCoordinatorDispatches {
		return coordDone, missing, "", nil
	}
	if err := writeJSON(statePath, map[string]any{"dispatches": dispatches + 1}); err != nil {
		return coordMissing, nil, "", err
	}
	text, err := coordinatorPrompt(assets, out, pr, "coordinator-"+pr+"-rest.json",
		fmt.Sprintf(restScope, strings.Join(missing, ", ")))
	if err != nil {
		return coordMissing, nil, "", err
	}
	if main, err := readText(filepath.Join(out, "prompts", "coordinator.md")); err == nil {
		if i := strings.Index(main, "\n\nOffline run:"); i >= 0 {
			text = strings.TrimRight(text, " \n") + main[i:]
		}
	}
	prompt := filepath.Join(out, "prompts", "coordinator-rest.md")
	return coordDispatch, missing, prompt, os.WriteFile(prompt, []byte(text), 0o644)
}

func orEmpty(v []any) []any {
	if v == nil {
		return []any{}
	}
	return v
}

type note struct {
	coordinator          string
	kept, dropped, restd int
	judgeFailed          bool
}

// finalIDs applies the coordinator and judge. A drop without a reason and
// evidence, or a duplicate of something not kept, is kept; ids the
// coordinator never accounted for are kept; the judge restores only valid drops.
func finalIDs(candidates []map[string]any, coord, judge map[string]any) (map[string]bool, note) {
	ids := map[string]bool{}
	for _, c := range candidates {
		ids[str(c["id"])] = true
	}
	if coord == nil {
		keep := map[string]bool{}
		for id := range ids {
			keep[id] = true
		}
		return keep, note{coordinator: "failed", kept: len(ids)}
	}
	kept := map[string]bool{}
	for _, id := range strList(coord["kept"]) {
		if ids[id] {
			kept[id] = true
		}
	}
	dropped := map[string]map[string]any{}
	var order []string
	for _, d := range drops(coord) {
		id := str(d["id"])
		if ids[id] && !kept[id] {
			if _, seen := dropped[id]; !seen {
				order = append(order, id)
			}
			dropped[id] = d
		}
	}
	for _, id := range order {
		if d := dropped[id]; str(d["reason"]) == "" || !nonEmpty(d["evidence"]) {
			kept[id] = true
			delete(dropped, id)
		}
	}
	for _, id := range order {
		if d, ok := dropped[id]; ok && str(d["reason"]) == "duplicate" && !kept[str(d["duplicate_of"])] {
			kept[id] = true
			delete(dropped, id)
		}
	}
	for id := range ids {
		if _, d := dropped[id]; !kept[id] && !d {
			kept[id] = true
		}
	}
	n := note{coordinator: "ok", kept: len(kept), dropped: len(dropped)}
	if judge != nil {
		for _, id := range strList(judge["restored"]) {
			if _, ok := dropped[id]; ok && !kept[id] {
				kept[id] = true
				n.restd++
			}
		}
	} else if len(dropped) > 0 {
		n.judgeFailed = true
	}
	return kept, n
}

func nonEmpty(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case string:
		return x != ""
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	}
	return true
}

// --- payload -----------------------------------------------------------------

func decoration(f finding) string {
	if d := str(f["decoration"]); d != "" {
		return d
	}
	switch strings.ToLower(fmt.Sprint(f["severity"])) {
	case "critical", "high":
		return "blocking"
	}
	return "non-blocking"
}

func where(f finding) string {
	path := str(f["path"])
	if path == "" {
		path = str(f["file"])
	}
	if path == "" {
		return ""
	}
	switch line := f["line"].(type) {
	case float64:
		if line != 0 {
			return fmt.Sprintf("`%s:%s`: ", path, strconv.FormatFloat(line, 'f', -1, 64))
		}
	case string:
		if line != "" {
			return fmt.Sprintf("`%s:%s`: ", path, line)
		}
	}
	return fmt.Sprintf("`%s`: ", path)
}

func remedy(f finding) string {
	for _, k := range []string{"suggestion", "fix", "remedy", "recommendation"} {
		if s := strings.TrimSpace(str(f[k])); s != "" {
			return s
		}
	}
	return ""
}

func plural(n int) string {
	if n == 1 {
		return ""
	}
	return "s"
}

// buildPayload writes review-payload.json and returns it with the note on
// how the coordinator and judge were applied.
func buildPayload(out, pr, model string) (map[string]any, note, error) {
	candidates := loadCandidates(out, pr)
	keep, n := finalIDs(candidates, asMap(readJSON(filepath.Join(out, "coordinator-"+pr+".json"))),
		asMap(readJSON(filepath.Join(out, "judge-"+pr+".json"))))
	analysis := asMap(readJSON(filepath.Join(out, "pr-analysis-"+pr+".json")))
	if analysis == nil {
		analysis = map[string]any{}
	}
	view := prView(out)
	bySource := map[string][]finding{}
	for _, c := range candidates {
		if !keep[str(c["id"])] {
			continue
		}
		f := finding{}
		for k, v := range asMap(c["finding"]) {
			f[k] = v
		}
		for _, k := range internalFields {
			delete(f, k)
		}
		source := str(c["source"])
		if source == "conventions" && str(f["rule_source"]) != "" {
			f["body"] = strings.TrimSpace(fmt.Sprintf("%s Rule: `%s`.", str(f["body"]), str(f["rule_source"])))
		}
		bySource[source] = append(bySource[source], f)
	}

	// The findings ledger reads these, so it holds exactly what was posted.
	if err := os.MkdirAll(filepath.Join(out, "final"), 0o700); err != nil {
		return nil, note{}, err
	}
	for _, source := range sources {
		found := bySource[source]
		if found == nil {
			found = []finding{}
		}
		if err := writeJSON(filepath.Join(out, "final", source+".json"), map[string]any{"findings": found}); err != nil {
			return nil, note{}, err
		}
	}

	langs := asMap(analysis["languages"])
	risk := strings.Join(strList(analysis["risk_class"]), ", ")
	if risk == "" {
		risk = "none"
	}
	detected := strings.Join(strList(langs["detected"]), ", ")
	if detected == "" {
		detected = str(langs["primary"])
	}
	if detected == "" {
		detected = "unknown"
	}
	files, _ := view["files"].([]any)
	sections := []map[string]any{{
		"title":        "Change Analysis",
		"summary_line": fmt.Sprintf("%d files; risk_class: %s", len(files), risk),
		"body":         fmt.Sprintf("Languages: %s. risk_class: %s.", detected, risk),
	}}
	panel := fmt.Sprintf("Panel: %d sonnet lenses", len(lenses))
	if w, _ := asMap(readJSON(filepath.Join(out, "windows.json")))["total"].(float64); w > 1 {
		panel += fmt.Sprintf(" over %d windows of the changed files", int(w))
	}
	panelBody := fmt.Sprintf("%s; coordinator (opus) kept %d of %d candidates, dropped %d; judge (sonnet) restored %d.",
		panel, n.kept, len(candidates), n.dropped, n.restd)
	if n.coordinator == "failed" {
		panelBody = fmt.Sprintf("%s; the coordinator failed, so all %d candidates were kept.", panel, len(candidates))
	} else if n.judgeFailed {
		panelBody += " The judge failed; the coordinator's drops stand."
	}
	var missing []string
	for _, l := range lenses {
		if readJSON(panelFile(out, l.slug)) == nil {
			missing = append(missing, l.name)
		}
	}
	if len(missing) > 0 {
		panelBody += " Missing lenses: " + strings.Join(missing, ", ") + "."
	}
	var final []finding
	for _, source := range sources {
		found := bySource[source]
		if source != "panel" && len(found) == 0 {
			continue
		}
		body := ""
		if source == "panel" {
			body = panelBody
		}
		if found == nil {
			found = []finding{}
		}
		sections = append(sections, map[string]any{
			"title": sectionOf[source], "summary_line": fmt.Sprintf("%d finding%s", len(found), plural(len(found))),
			"body": body, "findings": found})
		final = append(final, found...)
	}

	rank := func(f finding) int {
		if r, ok := severityRank[strings.ToLower(fmt.Sprint(f["severity"]))]; ok {
			return r
		}
		return len(severityRank)
	}
	var blocking []finding
	required, optional := []string{}, []string{}
	for _, f := range final {
		if decoration(f) == "blocking" {
			blocking = append(blocking, f)
		} else {
			optional = append(optional, strings.TrimSpace(where(f)+str(f["title"])))
		}
	}
	sort.SliceStable(blocking, func(i, j int) bool { return rank(blocking[i]) < rank(blocking[j]) })
	for _, f := range blocking {
		required = append(required, strings.TrimSpace(fmt.Sprintf("%s%s. %s", where(f), str(f["title"]), remedy(f))))
	}
	recommendation, rationale := "COMMENT", "Review completed - findings noted for consideration"
	if len(blocking) > 0 {
		var titles []string
		for _, f := range blocking[:min(3, len(blocking))] {
			titles = append(titles, str(f["title"]))
		}
		recommendation = "REQUEST_CHANGES"
		rationale = fmt.Sprintf("%d blocking finding%s: %s", len(blocking), plural(len(blocking)), strings.Join(titles, "; "))
	} else if analysis["security_sensitive"] == true {
		rationale = "Non-blocking findings; manual review required"
	}
	payload := map[string]any{
		"pr_url": str(view["url"]), "recommendation": recommendation, "rationale": rationale,
		"required_actions": required, "optional_improvements": optional, "sections": sections,
		"review_metadata": map[string]any{"tool_name": "review", "review_title": "Review",
			"tool_version": version, "model": model},
	}
	return payload, n, writeJSON(filepath.Join(out, "review-payload.json"), payload)
}

func payloadLine(payload map[string]any, n note) string {
	total := 0
	for _, s := range payload["sections"].([]map[string]any) {
		if f, ok := s["findings"].([]finding); ok {
			total += len(f)
		}
	}
	line := fmt.Sprintf("%s: %d findings; coordinator %s, kept %d, dropped %d, judge restored %d",
		payload["recommendation"], total, n.coordinator, n.kept, n.dropped, n.restd)
	if n.judgeFailed {
		line += "; judge failed"
	}
	return line
}
