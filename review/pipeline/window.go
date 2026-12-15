package main

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// A PR whose review context outgrows one window is split into windows of
// whole files, each reviewed by its own run of the panel, conventions,
// coordinator and judge, so every changed line reaches a lens in full and
// each window gets the lenses' whole attention. Files stay in diff order,
// which keeps a directory's files together.

const (
	windowChars    = 120_000 // review context per window, about 30k tokens
	maxWindows     = 6       // later files are listed, not expanded, in the last window
	maxOtherLines  = 300     // cap on the other-windows manifest
	hunksPerFile   = 4
	windowParallel = 2
)

// windowDoc is window.json, which marks an out dir as one window of a PR.
type windowDoc struct {
	Index    int      `json:"index"`
	Total    int      `json:"total"`
	Files    []string `json:"files"`
	Overflow []string `json:"overflow,omitempty"`
	Others   string   `json:"others,omitempty"`
}

func readWindow(out string) windowDoc {
	var w windowDoc
	m := asMap(readJSON(filepath.Join(out, "window.json")))
	if n, ok := m["index"].(float64); ok {
		w.Index = int(n)
	}
	if n, ok := m["total"].(float64); ok {
		w.Total = int(n)
	}
	w.Files, w.Overflow, w.Others = strList(m["files"]), strList(m["overflow"]), str(m["others"])
	return w
}

// planWindows packs the files of review.diff into windows of at most
// windowChars of rendered context. A file larger than a window gets one of its
// own; files past maxWindows join the last window as overflow. Generated files,
// which only conventions sees, go to the first window.
func planWindows(out, repo string) ([]windowDoc, error) {
	review, err := os.ReadFile(filepath.Join(out, "review.diff"))
	if err != nil {
		return nil, err
	}
	full, err := os.ReadFile(filepath.Join(out, "pr.diff"))
	if err != nil {
		return nil, err
	}
	var wins []windowDoc
	size := 0
	for _, b := range contextBlocks(string(review), repo) {
		last := len(wins) - 1
		switch {
		case last < 0 || (size > 0 && size+len(b.text) > windowChars && len(wins) < maxWindows):
			wins = append(wins, windowDoc{Files: []string{b.path}})
			size = len(b.text)
		case size+len(b.text) > windowChars:
			wins[last].Files = append(wins[last].Files, b.path)
			wins[last].Overflow = append(wins[last].Overflow, b.path)
		default:
			wins[last].Files = append(wins[last].Files, b.path)
			size += len(b.text)
		}
	}
	if len(wins) == 0 {
		wins = []windowDoc{{}}
	}
	inReview := map[string]bool{}
	for _, f := range splitDiff(string(review)) {
		inReview[f.path] = true
	}
	for _, f := range splitDiff(string(full)) {
		if f.path != "" && !inReview[f.path] {
			wins[0].Files = append(wins[0].Files, f.path)
		}
	}
	for i := range wins {
		wins[i].Index, wins[i].Total = i+1, len(wins)
	}
	return wins, nil
}

var hunkContext = regexp.MustCompile(`^@@ [^@]* @@ ?(.*)$`)

// othersManifest lists the files other windows review, each with the
// enclosing declarations its hunks name, so a lens can tell a caller changed.
func othersManifest(diff string, mine map[string]bool) string {
	var lines []string
	more := 0
	for _, f := range splitDiff(diff) {
		if f.path == "" || mine[f.path] {
			continue
		}
		if len(lines) >= maxOtherLines {
			more++
			continue
		}
		var where []string
		for _, l := range strings.Split(f.text, "\n") {
			if m := hunkContext.FindStringSubmatch(l); m != nil && strings.TrimSpace(m[1]) != "" && len(where) < hunksPerFile {
				where = append(where, strings.TrimSpace(m[1]))
			}
		}
		line := fmt.Sprintf("- %s (+%d/-%d)", f.path, f.added, f.removed)
		if len(where) > 0 {
			line += ": " + strings.Join(where, "; ")
		}
		lines = append(lines, line)
	}
	if more > 0 {
		lines = append(lines, fmt.Sprintf("- and %d more files", more))
	}
	return strings.Join(lines, "\n")
}

// writeWindowDirs creates out/windows/wK for each window: the PR's inputs,
// window.diff (the window's slice of pr.diff) and window.json.
func writeWindowDirs(out string, wins []windowDoc) ([]string, error) {
	full, err := os.ReadFile(filepath.Join(out, "pr.diff"))
	if err != nil {
		return nil, err
	}
	files := splitDiff(string(full))
	var dirs []string
	for _, w := range wins {
		dir := filepath.Join(out, "windows", fmt.Sprintf("w%d", w.Index))
		if err := os.MkdirAll(dir, 0o755); err != nil {
			return nil, err
		}
		for _, name := range []string{"pr-view.json", "pr.diff", "pr.files"} {
			if b, err := os.ReadFile(filepath.Join(out, name)); err == nil {
				if err := os.WriteFile(filepath.Join(dir, name), b, 0o644); err != nil {
					return nil, err
				}
			}
		}
		mine := map[string]bool{}
		for _, p := range w.Files {
			mine[p] = true
		}
		var slice strings.Builder
		for _, f := range files {
			if mine[f.path] {
				slice.WriteString(f.text)
			}
		}
		w.Others = othersManifest(string(full), mine)
		if err := os.WriteFile(filepath.Join(dir, "window.diff"), []byte(slice.String()), 0o644); err != nil {
			return nil, err
		}
		if err := os.WriteFile(filepath.Join(dir, "window.files"), []byte(strings.Join(w.Files, "\n")+"\n"), 0o644); err != nil {
			return nil, err
		}
		if err := writeJSON(filepath.Join(dir, "window.json"), w); err != nil {
			return nil, err
		}
		dirs = append(dirs, dir)
	}
	return dirs, nil
}

// outsideWindow reports a finding anchored in a changed file another window
// owns; that window reviews it, so keeping both would post it twice.
func outsideWindow(out string) func(finding) bool {
	w := readWindow(out)
	if w.Total < 2 {
		return func(finding) bool { return false }
	}
	mine := map[string]bool{}
	for _, p := range w.Files {
		mine[p] = true
	}
	changed := map[string]bool{}
	if b, err := os.ReadFile(filepath.Join(out, "pr.diff")); err == nil {
		for _, f := range splitDiff(string(b)) {
			changed[f.path] = true
		}
	}
	return func(f finding) bool {
		p := str(f["path"])
		return p != "" && changed[p] && !mine[p]
	}
}

// mergeWindows writes the PR-level candidates, coordinator and judge files
// from each window's, renumbering ids, so buildPayload applies them as for one
// window. A finding two windows both kept, anchored nowhere either owns, is
// dropped as a duplicate of the first.
func mergeWindows(out, pr string, dirs []string) error {
	var cands []any
	kept, dropped, restored := []any{}, []any{}, []any{}
	panel := map[string][]any{}
	missingLens := map[string]bool{}
	firstOf := map[string]string{}
	for k, dir := range dirs {
		ids := map[string]string{}
		wc := loadCandidates(dir, pr)
		for _, c := range wc {
			id := fmt.Sprintf("c%d", len(cands)+1)
			ids[str(c["id"])] = id
			cands = append(cands, map[string]any{"id": id, "source": c["source"], "finding": c["finding"], "window": k + 1})
		}
		coord := asMap(readJSON(filepath.Join(dir, "coordinator-"+pr+".json")))
		judge := asMap(readJSON(filepath.Join(dir, "judge-"+pr+".json")))
		final, _ := finalIDs(wc, coord, judge)
		if coord == nil {
			for _, c := range wc {
				kept = append(kept, ids[str(c["id"])])
			}
		} else {
			for _, id := range strList(coord["kept"]) {
				if ids[id] != "" {
					kept = append(kept, ids[id])
				}
			}
			for _, d := range drops(coord) {
				if ids[str(d["id"])] == "" {
					continue
				}
				m := map[string]any{}
				for key, v := range d {
					m[key] = v
				}
				m["id"] = ids[str(d["id"])]
				if dup := str(d["duplicate_of"]); dup != "" {
					m["duplicate_of"] = ids[dup]
				}
				dropped = append(dropped, m)
			}
		}
		for _, id := range strList(judge["restored"]) {
			if ids[id] != "" {
				restored = append(restored, ids[id])
			}
		}
		owned := map[string]bool{}
		for _, p := range readWindow(dir).Files {
			owned[p] = true
		}
		for _, c := range wc {
			f := asMap(c["finding"])
			if !final[str(c["id"])] || owned[str(f["path"])] {
				continue
			}
			key := strings.ToLower(str(f["path"]) + "|" + strings.TrimSpace(orStr(str(f["dedupe_key"]), str(f["title"]))))
			id := ids[str(c["id"])]
			if first, seen := firstOf[key]; seen {
				kept, restored = without(kept, id), without(restored, id)
				dropped = append(dropped, map[string]any{"id": id, "reason": "duplicate", "duplicate_of": first,
					"evidence": fmt.Sprintf("window %d kept the same finding as %s", k+1, first)})
				continue
			}
			// A duplicate stands only if its original is kept, so an original
			// the judge restored becomes kept.
			if inList(restored, id) {
				restored, kept = without(restored, id), append(kept, id)
				dropped = withoutDrop(dropped, id)
			}
			firstOf[key] = id
		}
		for _, l := range lenses {
			doc := readJSON(panelFile(dir, l.slug))
			if doc == nil {
				missingLens[l.slug] = true
				continue
			}
			for _, f := range findingsOf(doc) {
				panel[l.slug] = append(panel[l.slug], f)
			}
		}
	}
	if cands == nil {
		cands = []any{}
	}
	if err := os.MkdirAll(filepath.Dir(panelFile(out, lenses[0].slug)), 0o755); err != nil {
		return err
	}
	for _, l := range lenses {
		if missingLens[l.slug] {
			continue
		}
		if err := writeJSON(panelFile(out, l.slug), map[string]any{"findings": orEmpty(panel[l.slug])}); err != nil {
			return err
		}
	}
	if err := writeJSON(filepath.Join(out, "candidates-"+pr+".json"), map[string]any{"candidates": cands}); err != nil {
		return err
	}
	if err := writeJSON(filepath.Join(out, "coordinator-"+pr+".json"), map[string]any{"kept": kept, "dropped": dropped}); err != nil {
		return err
	}
	return writeJSON(filepath.Join(out, "judge-"+pr+".json"), map[string]any{"restored": restored})
}

func without(list []any, id string) []any {
	out := []any{}
	for _, v := range list {
		if v != id {
			out = append(out, v)
		}
	}
	return out
}

func inList(list []any, id string) bool {
	for _, v := range list {
		if v == id {
			return true
		}
	}
	return false
}

func withoutDrop(list []any, id string) []any {
	out := []any{}
	for _, d := range list {
		if str(asMap(d)["id"]) != id {
			out = append(out, d)
		}
	}
	return out
}

func orStr(s, fallback string) string {
	if s != "" {
		return s
	}
	return fallback
}
