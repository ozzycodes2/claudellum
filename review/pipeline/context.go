package main

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

// review-context.xml gives the panel each change inside the code around it:
// the enclosing function or class at the PR head, the headers of the scopes
// around that, and the file's imports. Scopes come from line heuristics, not a
// parser: the nearest declaration above a change whose body, ended by brace
// depth or indentation, still covers it. A change outside any scope gets a
// fixed window. review.diff stays the source of truth.

const (
	maxScopeLines  = 150 // a longer scope is cut to a window around its changes
	scopeWindow    = 20  // lines kept either side of a change in a cut scope
	topLevelWindow = 10  // lines either side of a change outside any scope
	maxImportLines = 40
	maxFileChars   = 2 * windowChars // a file rendered past this is listed, not expanded
)

type span struct{ start, end int } // 1-based new-side lines

var hunkRe = regexp.MustCompile(`^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@`)

// fileChanges returns the changed new-side spans of a file and the deleted
// lines keyed by the new-side line they sat before.
func fileChanges(f fileDiff) (spans []span, added map[int]bool, deleted map[int][]string) {
	added, deleted = map[int]bool{}, map[int][]string{}
	n, in := 0, false
	var touched []int
	for _, line := range strings.Split(f.text, "\n") {
		if m := hunkRe.FindStringSubmatch(line); m != nil {
			n, _ = strconv.Atoi(m[1])
			in = true
			continue
		}
		if !in || line == "" {
			continue
		}
		switch line[0] {
		case '+':
			added[n] = true
			touched = append(touched, n)
			n++
		case '-':
			deleted[n] = append(deleted[n], line[1:])
			touched = append(touched, n)
		case ' ':
			n++
		}
	}
	for _, t := range touched {
		if k := len(spans) - 1; k >= 0 && t <= spans[k].end+3 {
			spans[k].end = max(spans[k].end, t)
		} else {
			spans = append(spans, span{t, t})
		}
	}
	return
}

type declPattern struct {
	kind string
	re   *regexp.Regexp // group 1 is the indent, group 2 the name
}

const modifiers = `(?:(?:export|default|public|private|protected|internal|static|final|abstract|sealed|override|virtual|async|readonly|open|data|pub(?:\([^)]*\))?|unsafe|extern|@\w+(?:\([^)]*\))?)\s+)*`

var declPatterns = []declPattern{
	{"class", regexp.MustCompile(`^(\s*)` + modifiers + `(?:class|interface|struct|enum|trait|module|object|record|impl(?:<[^>]*>)?)\s+([A-Za-z_]\w*(?:::\w+)*)`)},
	{"type", regexp.MustCompile(`^(\s*)type\s+(\w+)(?:\[[^\]]*\])?\s+(?:struct|interface)\b`)},
	{"function", regexp.MustCompile(`^(\s*)` + modifiers + `(?:def|fn|fun)\s+(\w+[?!]?)`)},
	{"function", regexp.MustCompile(`^(\s*)func\s+(?:\([^)]*\)\s*)?(\w+)`)},
	{"function", regexp.MustCompile(`^(\s*)` + modifiers + `function\s*\*?\s*(\w+)`)},
	{"function", regexp.MustCompile(`^(\s*)` + modifiers + `(?:const|let|var)\s+(\w+)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|\w+\s*=>)`)},
	{"method", regexp.MustCompile(`^(\s*)` + modifiers + `(?:[\w<>\[\],.?]+\s+)?(\w+)\s*\([^;]*\)\s*(?::\s*[^{=;]+)?(?:throws\s+[\w., ]+)?\s*\{\s*$`)},
}

var notNames = map[string]bool{"if": true, "for": true, "while": true, "switch": true, "catch": true, "else": true,
	"return": true, "function": true, "new": true, "with": true, "synchronized": true, "using": true, "lock": true,
	"foreach": true, "do": true, "try": true, "elif": true, "when": true, "match": true, "loop": true}

type scope struct {
	kind, name string
	start, end int // 1-based, inclusive
}

func declAt(line string) (kind, name, indent string, ok bool) {
	if first, _, _ := strings.Cut(strings.TrimSpace(line), " "); notNames[strings.TrimRight(first, "({")] {
		return "", "", "", false
	}
	for _, p := range declPatterns {
		if m := p.re.FindStringSubmatch(line); m != nil && !notNames[m[2]] {
			return p.kind, m[2], m[1], true
		}
	}
	return "", "", "", false
}

func indentWidth(s string) int {
	return len(strings.ReplaceAll(s, "\t", "    "))
}

var (
	quotedRe  = regexp.MustCompile(`"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|` + "`[^`]*`")
	commentRe = regexp.MustCompile(`(//|#).*$`)
)

// scopeEnd ends a scope where its braces close, or where indentation returns
// to the declaration's level when no brace opens it.
func scopeEnd(lines []string, i int, indent string, byIndent bool) int {
	if !byIndent {
		depth, opened := 0, false
		for j := i; j < len(lines); j++ {
			code := commentRe.ReplaceAllString(quotedRe.ReplaceAllString(lines[j], `""`), "")
			for _, c := range code {
				switch c {
				case '{':
					depth++
					opened = true
				case '}':
					depth--
				}
			}
			if opened && depth <= 0 {
				return j + 1
			}
			if !opened && j-i >= 3 {
				break
			}
		}
	}
	base, last := indentWidth(indent), i+1
	for j := i + 1; j < len(lines); j++ {
		t := strings.TrimSpace(lines[j])
		if t == "" {
			continue
		}
		w := indentWidth(lines[j][:len(lines[j])-len(strings.TrimLeft(lines[j], " \t"))])
		if w <= base {
			if t == "end" || strings.HasPrefix(t, ")") || strings.HasPrefix(t, "}") || strings.HasPrefix(t, "]") {
				return j + 1
			}
			break
		}
		last = j + 1
	}
	return last
}

// enclosing returns the scopes covering all of s, innermost first.
func enclosing(lines []string, s span, byIndent bool) []scope {
	var out []scope
	floor := s.end
	for j := min(s.start, len(lines)) - 1; j >= 0 && s.start-j < 3000; j-- {
		kind, name, indent, ok := declAt(lines[j])
		if !ok {
			continue
		}
		if end := scopeEnd(lines, j, indent, byIndent); end >= floor {
			out = append(out, scope{kind, name, j + 1, end})
			floor = end
		}
	}
	return out
}

var importRe = regexp.MustCompile(`^(?:import\b|from\s+\S+\s+import\b|package\s|using\s+[\w.]+\s*;|#\s*include\b|use\s+[\w:{]|require(?:_relative)?\b|extern\s+crate\b|(?:const|let|var)\s+.+=\s*require\()`)

// imports returns the file's import lines, including parenthesised blocks.
func imports(lines []string) []int {
	var out []int
	open := false
	for i, l := range lines {
		if i >= 300 || len(out) >= maxImportLines {
			break
		}
		if open || importRe.MatchString(l) {
			out = append(out, i+1)
			t := strings.TrimSpace(l)
			if strings.HasSuffix(t, "(") || (strings.HasSuffix(t, "{") && !open) {
				open = true
			} else if open && (strings.HasPrefix(t, ")") || strings.HasPrefix(t, "}")) {
				open = false
			}
		}
	}
	return out
}

// view is one rendered block of a file: a scope or window and its changes.
type view struct {
	kind, name string
	start, end int
	outer      []scope
	spans      []span
	cut        bool
}

func views(lines []string, spans []span, byIndent bool) []view {
	var out []view
	for _, s := range spans {
		chain := enclosing(lines, s, byIndent)
		v := view{start: max(1, s.start-topLevelWindow), end: min(len(lines), s.end+topLevelWindow), spans: []span{s}}
		if len(chain) > 0 {
			inner := chain[0]
			v = view{kind: inner.kind, name: inner.name, start: inner.start, end: inner.end, outer: chain[1:], spans: []span{s}}
		}
		if k := len(out) - 1; k >= 0 && out[k].name == v.name && out[k].start == v.start {
			out[k].spans = append(out[k].spans, s)
			out[k].end = max(out[k].end, v.end)
			continue
		}
		if k := len(out) - 1; k >= 0 && out[k].name == "" && v.name == "" && v.start <= out[k].end+1 {
			out[k].spans = append(out[k].spans, s)
			out[k].end = max(out[k].end, v.end)
			continue
		}
		out = append(out, v)
	}
	for i := range out {
		out[i].cut = out[i].name != "" && out[i].end-out[i].start+1 > maxScopeLines
	}
	return out
}

// shown reports whether line n of a view is printed; a cut scope keeps its
// first line and a window around each change.
func (v view) shown(n int) bool {
	if !v.cut || n == v.start {
		return true
	}
	for _, s := range v.spans {
		if n >= s.start-scopeWindow && n <= s.end+scopeWindow {
			return true
		}
	}
	return false
}

// marked prefixes line n with + when the PR added it.
func marked(added map[int]bool, n int, line string) string {
	mark := " "
	if added[n] {
		mark = "+"
	}
	return fmt.Sprintf("%s%d  %s\n", mark, n, line)
}

func renderFile(path string, lines []string, f fileDiff) (string, int) {
	spans, added, deleted := fileChanges(f)
	imps := imports(lines)
	isImport := map[int]bool{}
	for _, n := range imps {
		isImport[n] = true
	}
	var rest []span
	for _, s := range spans {
		if !isImport[s.start] || !isImport[s.end] || len(deleted[s.start]) > 0 {
			rest = append(rest, s)
		}
	}
	byIndent := strings.HasSuffix(path, ".py") || strings.HasSuffix(path, ".pyi") || strings.HasSuffix(path, ".rb")
	var b strings.Builder
	count := 0
	fmt.Fprintf(&b, "<file path=%q>\n", path)
	if len(imps) > 0 {
		b.WriteString("<imports>\n")
		for _, n := range imps {
			b.WriteString(marked(added, n, lines[n-1]))
		}
		b.WriteString("</imports>\n")
		count += len(imps)
	}
	for _, v := range views(lines, rest, byIndent) {
		var ranges []string
		for _, s := range v.spans {
			ranges = append(ranges, fmt.Sprintf("%d-%d", s.start, s.end))
		}
		attrs := fmt.Sprintf("lines=%q", strings.Join(ranges, ","))
		if v.name != "" {
			attrs = fmt.Sprintf("in=\"%s %s\" scope=\"%d-%d\" %s", v.kind, v.name, v.start, v.end, attrs)
		}
		if v.cut {
			attrs += ` cut="true"`
		}
		fmt.Fprintf(&b, "<change %s>\n", attrs)
		for i := len(v.outer) - 1; i >= 0; i-- {
			o := v.outer[i]
			fmt.Fprintf(&b, "<within %s=%q line=\"%d\">%s</within>\n", o.kind, o.name, o.start, strings.TrimSpace(lines[o.start-1]))
		}
		gap := false
		for n := v.start; n <= v.end+1; n++ {
			for _, d := range deleted[n] {
				fmt.Fprintf(&b, "-  %s\n", d)
				count++
			}
			if n > v.end || n > len(lines) {
				continue
			}
			if !v.shown(n) {
				if !gap {
					b.WriteString("   ...\n")
				}
				gap = true
				continue
			}
			gap = false
			b.WriteString(marked(added, n, lines[n-1]))
			count++
		}
		b.WriteString("</change>\n")
	}
	b.WriteString("</file>\n")
	return b.String(), count
}

// renderNewFile prints an added file whole, from its diff.
func renderNewFile(f fileDiff) (string, int) {
	var b strings.Builder
	fmt.Fprintf(&b, "<file path=%q status=\"new\">\n", f.path)
	n, in := 0, false
	for _, line := range strings.Split(f.text, "\n") {
		if hunkRe.MatchString(line) {
			in = true
			continue
		}
		if in && strings.HasPrefix(line, "+") {
			n++
			fmt.Fprintf(&b, "+%d  %s\n", n, line[1:])
		}
	}
	b.WriteString("</file>\n")
	return b.String(), n
}

// block is one changed file's rendering; an empty text means it is listed,
// not expanded.
type block struct{ path, text string }

// contextBlocks renders every file of diff: modified files as their changes
// in scope, read at the PR head in repo, and new files whole. Deleted, binary,
// unreadable and oversized files get an empty text.
func contextBlocks(diff, repo string) []block {
	var out []block
	for _, f := range splitDiff(diff) {
		if f.path == "" {
			continue
		}
		b := block{path: f.path}
		switch {
		case strings.Contains(f.text, "\n+++ /dev/null") || strings.Contains(f.text, "\nBinary files "):
		case strings.Contains(f.text, "\n--- /dev/null"):
			b.text, _ = renderNewFile(f)
		default:
			if src, err := os.ReadFile(filepath.Join(repo, f.path)); err == nil {
				b.text, _ = renderFile(f.path, strings.Split(strings.TrimSuffix(string(src), "\n"), "\n"), f)
			}
		}
		if len(b.text) > maxFileChars {
			b.text = ""
		}
		out = append(out, b)
	}
	return out
}

// writeReviewContext writes review-context.xml for review.diff. Files a
// window lists as overflow are named, not expanded.
func writeReviewContext(out, repo string) error {
	diff, err := os.ReadFile(filepath.Join(out, "review.diff"))
	if err != nil {
		return err
	}
	overflow := map[string]bool{}
	for _, p := range readWindow(out).Overflow {
		overflow[p] = true
	}
	var b strings.Builder
	var skipped []string
	b.WriteString("<review_context>\n")
	for _, blk := range contextBlocks(string(diff), repo) {
		if blk.text == "" || overflow[blk.path] {
			skipped = append(skipped, blk.path)
			continue
		}
		b.WriteString(blk.text)
	}
	if len(skipped) > 0 {
		fmt.Fprintf(&b, "<not_expanded reason=\"deleted, binary, unreadable, or over the size budget; read them in review.diff\">%s</not_expanded>\n",
			strings.Join(skipped, " "))
	}
	b.WriteString("</review_context>\n")
	return os.WriteFile(filepath.Join(out, "review-context.xml"), []byte(b.String()), 0o644)
}
