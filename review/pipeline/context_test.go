package main

import (
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

const pySource = `import os
from typing import List


class Store:
    def __init__(self):
        self.items = []

    def add(self, item):
        if item:
            self.items.append(item)
            self.items.sort()
        return len(self.items)


def helper():
    return os.getcwd() + '/'
`

// pyDiff adds a line inside Store.add and changes helper's body.
const pyDiff = "diff --git a/store.py b/store.py\n--- a/store.py\n+++ b/store.py\n" +
	"@@ -9,6 +9,7 @@ class Store:\n     def add(self, item):\n         if item:\n             self.items.append(item)\n+            self.items.sort()\n         return len(self.items)\n \n \n" +
	"@@ -15,2 +16,2 @@\n def helper():\n-    return os.getcwd()\n+    return os.getcwd() + '/'\n"

const goSource = `package store

import (
	"fmt"
	"strings"
)

type Store struct {
	items []string
}

func (s *Store) Add(item string) int {
	if item != "" {
		s.items = append(s.items, strings.TrimSpace(item))
	}
	return len(s.items)
}

func Name() string { return fmt.Sprint("store") }
`

func writeRepo(t *testing.T, files map[string]string) string {
	t.Helper()
	repo := t.TempDir()
	for path, text := range files {
		os.MkdirAll(filepath.Dir(filepath.Join(repo, path)), 0o755)
		os.WriteFile(filepath.Join(repo, path), []byte(text), 0o644)
	}
	return repo
}

func contextFor(t *testing.T, repo, diff string) string {
	t.Helper()
	out := t.TempDir()
	os.WriteFile(filepath.Join(out, "review.diff"), []byte(diff), 0o644)
	if err := writeReviewContext(out, repo); err != nil {
		t.Fatal(err)
	}
	b, _ := os.ReadFile(filepath.Join(out, "review-context.xml"))
	return string(b)
}

func TestFileChangesGroupsNearbyLinesAndKeepsDeletions(t *testing.T) {
	spans, added, deleted := fileChanges(splitDiff(pyDiff)[0])
	if !reflect.DeepEqual(spans, []span{{12, 12}, {17, 17}}) {
		t.Errorf("spans = %v", spans)
	}
	if !added[12] || !added[17] || added[16] {
		t.Errorf("added = %v", added)
	}
	if !reflect.DeepEqual(deleted[17], []string{"    return os.getcwd()"}) {
		t.Errorf("deleted = %v", deleted)
	}
}

func TestPythonScopesEndByIndentation(t *testing.T) {
	lines := strings.Split(pySource, "\n")
	chain := enclosing(lines, span{11, 11}, true)
	want := []scope{{"function", "add", 9, 13}, {"class", "Store", 5, 13}}
	if !reflect.DeepEqual(chain, want) {
		t.Errorf("chain = %v", chain)
	}
	if got := enclosing(lines, span{1, 1}, true); len(got) != 0 {
		t.Errorf("import line is in no scope: %v", got)
	}
}

func TestBraceScopesEndWhereBracesClose(t *testing.T) {
	lines := strings.Split(goSource, "\n")
	if got := enclosing(lines, span{14, 14}, false); !reflect.DeepEqual(got, []scope{{"function", "Add", 12, 17}}) {
		t.Errorf("Add = %v", got)
	}
	if got := enclosing(lines, span{19, 19}, false); !reflect.DeepEqual(got, []scope{{"function", "Name", 19, 19}}) {
		t.Errorf("one-line func = %v", got)
	}
	if got := enclosing(lines, span{9, 9}, false); !reflect.DeepEqual(got, []scope{{"type", "Store", 8, 10}}) {
		t.Errorf("struct = %v", got)
	}
	// A span running past a scope belongs to the scope around both.
	if got := enclosing(lines, span{16, 19}, false); len(got) != 0 {
		t.Errorf("span across two funcs = %v", got)
	}
}

func TestDeclarationsAcrossLanguages(t *testing.T) {
	cases := map[string]string{
		"export default async function load(a) {":              "function load",
		"  const onClick = async (e) => {":                     "function onClick",
		"  public static List<String> names(int n) {":          "method names",
		"  connect(cb) {":                                      "method connect",
		"pub(crate) async fn run(&self) -> Result<()> {":       "function run",
		"export class Pool extends EventEmitter {":             "class Pool",
		"  @Override public void close() throws IOException {": "method close",
	}
	for line, want := range cases {
		kind, name, _, ok := declAt(line)
		if !ok || kind+" "+name != want {
			t.Errorf("%q: %s %s %v", line, kind, name, ok)
		}
	}
	for _, line := range []string{"  if (x) {", "  } else if (y) {", "  for (const a of b) {", "  return foo(x) {"} {
		if _, _, _, ok := declAt(line); ok {
			t.Errorf("%q is not a declaration", line)
		}
	}
}

func TestImportsIncludeParenthesisedBlocks(t *testing.T) {
	if got := imports(strings.Split(goSource, "\n")); !reflect.DeepEqual(got, []int{1, 3, 4, 5, 6}) {
		t.Errorf("go imports = %v", got)
	}
	py := "from a import (\n    b,\n    c,\n)\nimport os\n\ndef f():\n    import sys\n"
	if got := imports(strings.Split(py, "\n")); !reflect.DeepEqual(got, []int{1, 2, 3, 4, 5}) {
		t.Errorf("py imports = %v", got)
	}
}

func TestContextPlacesChangesInTheirScopes(t *testing.T) {
	got := contextFor(t, writeRepo(t, map[string]string{"store.py": pySource}), pyDiff)
	for _, want := range []string{
		`<file path="store.py">`,
		"<imports>\n 1  import os\n 2  from typing import List\n</imports>",
		`<change in="function add" scope="9-13" lines="12-12">`,
		`<within class="Store" line="5">class Store:</within>`,
		"+12              self.items.sort()",
		`<change in="function helper" scope="16-17" lines="17-17">`,
		"-      return os.getcwd()\n+17      return os.getcwd() + '/'",
	} {
		if !strings.Contains(got, want) {
			t.Errorf("missing %q in:\n%s", want, got)
		}
	}
	if strings.Contains(got, "not_expanded") {
		t.Error("nothing should be left unexpanded")
	}
}

func TestImportOnlyChangesShowInTheImportBlock(t *testing.T) {
	diff := "diff --git a/s.go b/s.go\n--- a/s.go\n+++ b/s.go\n@@ -3,3 +3,4 @@\n import (\n \t\"fmt\"\n+\t\"strings\"\n )\n"
	got := contextFor(t, writeRepo(t, map[string]string{"s.go": goSource}), diff)
	if !strings.Contains(got, "+5  \t\"strings\"") || strings.Contains(got, "<change") {
		t.Errorf("context:\n%s", got)
	}
}

func TestLongScopesAreCutAroundTheirChanges(t *testing.T) {
	var b strings.Builder
	b.WriteString("func Big() {\n")
	for i := 2; i <= 299; i++ {
		fmt.Fprintf(&b, "\tx%d()\n", i)
	}
	b.WriteString("}\n")
	diff := "diff --git a/big.go b/big.go\n--- a/big.go\n+++ b/big.go\n@@ -150,3 +150,3 @@\n \tx150()\n-\told()\n+\tx151()\n \tx152()\n"
	got := contextFor(t, writeRepo(t, map[string]string{"big.go": b.String()}), diff)
	for _, want := range []string{`scope="1-300" lines="151-151" cut="true"`, " 1  func Big() {\n   ...\n 131  ", "+151  \tx151()", " 171  \tx171()\n   ...\n"} {
		if !strings.Contains(got, want) {
			t.Errorf("missing %q in:\n%s", want, got)
		}
	}
	if strings.Contains(got, " 172  ") {
		t.Error("cut scope kept lines outside its windows")
	}
}

func TestTopLevelChangesGetOneMergedWindow(t *testing.T) {
	src := strings.Repeat("x = 1\n", 40)
	diff := "diff --git a/c.py b/c.py\n--- a/c.py\n+++ b/c.py\n@@ -20,1 +20,1 @@\n-x = 0\n+x = 1\n@@ -28,1 +28,1 @@\n-x = 0\n+x = 1\n"
	got := contextFor(t, writeRepo(t, map[string]string{"c.py": src}), diff)
	if strings.Count(got, "<change ") != 1 || !strings.Contains(got, `<change lines="20-20,28-28">`) ||
		!strings.Contains(got, " 10  x = 1") || !strings.Contains(got, " 38  x = 1") || strings.Contains(got, " 39  ") {
		t.Errorf("context:\n%s", got)
	}
}

func TestNewFilesShowWholeAndOthersAreNotExpanded(t *testing.T) {
	added := "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1 @@\n+x = 1\n"
	removed := "diff --git a/old.py b/old.py\ndeleted file mode 100644\n--- a/old.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x = 1\n"
	binary := "diff --git a/logo.png b/logo.png\nBinary files a/logo.png and b/logo.png differ\n"
	gone := "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ b/gone.py\n@@ -1 +1 @@\n-a\n+b\n"
	huge := "diff --git a/huge.py b/huge.py\n--- a/huge.py\n+++ b/huge.py\n@@ -1 +1 @@\n-a\n" + strings.Repeat("+b\n", maxFileChars/4)
	repo := writeRepo(t, map[string]string{"huge.py": strings.Repeat("b\n", maxFileChars/4)})
	got := contextFor(t, repo, "preamble\n"+added+removed+binary+gone+huge)
	if !strings.Contains(got, ">old.py logo.png gone.py huge.py</not_expanded>") ||
		!strings.Contains(got, "<file path=\"new.py\" status=\"new\">\n+1  x = 1\n</file>") || strings.Count(got, "<file ") != 1 {
		t.Errorf("context:\n%s", got)
	}
	if err := writeReviewContext(t.TempDir(), repo); err == nil {
		t.Error("expected an error without review.diff")
	}
}

func TestPanelPromptInlinesTheReviewContext(t *testing.T) {
	out := newDir(t)
	repo := writeRepo(t, map[string]string{"src/app.py": "def admin():\n    check()\n    pass\n"})
	if _, err := renderPrompts("", out, repo, pr, true); err != nil {
		t.Fatal(err)
	}
	const change = `<change in="function admin" scope="1-3" lines="2-2">`
	ctx, _ := os.ReadFile(filepath.Join(out, "review-context.xml"))
	if !strings.Contains(string(ctx), change) {
		t.Errorf("context:\n%s", ctx)
	}
	// The code and shared instructions are in one system prompt for every
	// lens; each lens prompt holds only its own section.
	shared, _ := promptText(out, sharedPrompt)
	if !strings.Contains(shared, change) || !strings.Contains(shared, "It covers every changed file.") ||
		!strings.Contains(shared, "## Anti-patterns") || strings.Contains(shared, "{{") ||
		strings.Contains(shared, "Changed in other windows") || strings.Contains(shared, "## Your lens") {
		t.Errorf("shared prompt:\n%s", shared)
	}
	reliability, _ := promptText(out, "panelist-3-reliability")
	if strings.Contains(reliability, change) || !strings.Contains(reliability, `You are the "Reliability & Operations" panelist`) ||
		strings.Contains(reliability, "{{") {
		t.Errorf("panel prompt:\n%s", reliability)
	}
}

func TestFillDoesNotExpandPlaceholdersInValues(t *testing.T) {
	got := fill("{{A}} {{B}}", map[string]string{"A": "{{B}}", "B": "b"})
	if got != "{{B}} b" {
		t.Errorf("fill = %q", got)
	}
}
