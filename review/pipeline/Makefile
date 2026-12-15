VERSION ?= $(shell python3 -c 'import json;print(json.load(open("../.claude-plugin/plugin.json"))["version"])')
LDFLAGS := -s -w -X main.version=$(VERSION)

.PHONY: build test

build:
	CGO_ENABLED=0 go build -trimpath -ldflags "$(LDFLAGS)" -o bin/review-pipeline .

test:
	go vet ./...
	go test -cover ./...
