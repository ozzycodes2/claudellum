package main

import (
	"embed"
	"io/fs"
	"os"
)

// The prompt templates ship inside the binary, so it runs the same from the
// review skill, a container image or a GitHub Action, with no plugin
// directory beside it.
//
//go:embed assets
var embedded embed.FS

// version is recorded in the payload; builds set it with
// -ldflags "-X main.version=<version>".
var version = "dev"

// assetFS returns the templates in dir, or the embedded ones if dir is empty.
// A directory lets prompt edits be tried without rebuilding.
func assetFS(dir string) fs.FS {
	if dir != "" {
		return os.DirFS(dir)
	}
	sub, err := fs.Sub(embedded, "assets")
	if err != nil {
		panic(err)
	}
	return sub
}

func readAsset(dir, name string) (string, error) {
	b, err := fs.ReadFile(assetFS(dir), name)
	return string(b), err
}
