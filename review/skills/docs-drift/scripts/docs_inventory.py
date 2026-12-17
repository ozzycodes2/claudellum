#!/usr/bin/env python3
"""Inventory a repo's documentation surface for drift review.

Read-only. Emits one JSON object to stdout; diagnostics go to stderr. No
third-party dependencies (Python 3.9+ stdlib only), so it runs anywhere the
review does.

The output feeds the docs-drift skill: it enumerates the docs tree, parses ADR
files and the ADR index so they can be cross-checked, guesses source->rendered
artifact pairs, and reports CHANGELOG/README presence.

Usage:
  docs_inventory.py [--repo-root DIR] [--docs-dir REL] [--adrs-dir REL]
  docs_inventory.py --pr-url URL [--output-dir DIR] [--repo-root DIR] ...

Options:
  --repo-root DIR   Repository root (default: current directory; with
                    --pr-url, the git top level of the current directory).
  --docs-dir REL    Docs dir relative to repo root (default: docs).
  --adrs-dir REL    ADR dir relative to docs dir (default: adrs).
  --pr-url URL      Set up the docs-drift run instead of printing the
                    inventory: write it to OUTPUT_DIR/docs-inventory.json,
                    capture pr.diff and pr.files with gh unless OUTPUT_DIR
                    already holds a non-empty pr.diff, and print key=value
                    lines (pr_number, output_dir, repo_root, inventory,
                    captured).
  --output-dir DIR  With --pr-url; default: a new private temp dir.
  -h, --help        Show this help.

The --pr-url mode exists because a Claude Code session isolated in a worktree
refuses redirection, `$(...)` and `if` blocks, which is how the skill used to
do this setup.

Exit codes:
  0  inventory produced (even if the docs dir is absent — see docs_dir_exists)
  1  --pr-url: gh could not capture the PR
  2  bad arguments
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DOC_EXTS = {".md", ".rst", ".txt", ".yaml", ".yml", ".adoc"}
RENDERED_EXTS = {".html", ".htm"}

STATUS_RE = re.compile(r"^\s*(?:[-*]\s*)?\*{0,2}status\*{0,2}\s*:?\s*(.+?)\s*$", re.I)
SUPERSEDES_RE = re.compile(r"supersed(?:es|ed by)\s+(\d{3,4})", re.I)
AMENDED_RE = re.compile(r"amend(?:s|ed by)\s+(\d{3,4})", re.I)
ADR_FILE_RE = re.compile(r"^(\d{3,4})[-_].+\.md$", re.I)
# A markdown table row that starts with a link to an ADR file.
INDEX_ROW_RE = re.compile(r"\|\s*\[?(\d{3,4})\]?[^|]*\|(.+)$")


def warn(msg: str) -> None:
    print(f"docs_inventory: {msg}", file=sys.stderr)


def read_text(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:  # unreadable file — report, keep going
        warn(f"cannot read {p}: {e}")
        return ""


def parse_adr_file(p: Path) -> dict:
    text = read_text(p)
    status = None
    supersedes, amends = [], []
    for line in text.splitlines()[:40]:  # status lives near the top
        m = STATUS_RE.match(line)
        if m and status is None:
            status = m.group(1).strip()
        supersedes += SUPERSEDES_RE.findall(line)
        amends += AMENDED_RE.findall(line)
    num = p.name[:4].lstrip("0") or "0"
    return {
        "file": p.name,
        "number": num,
        "status": status,
        "supersedes_or_superseded_by": sorted(set(supersedes)),
        "amends_or_amended_by": sorted(set(amends)),
    }


def parse_index(index_path: Path) -> list[dict]:
    rows = []
    for line in read_text(index_path).splitlines():
        m = INDEX_ROW_RE.search(line)
        if not m:
            continue
        rest = m.group(2)
        # Last non-empty pipe-separated cell is usually Status.
        cells = [c.strip() for c in rest.split("|") if c.strip()]
        rows.append({"number": m.group(1).lstrip("0") or "0",
                     "status_cell": cells[-1] if cells else None})
    return rows


def guess_rendered_pairs(docs_dir: Path, repo_root: Path) -> list[dict]:
    """Pair a likely source with a likely generated artifact.

    Heuristics, not proof: an OpenAPI spec next to an .html render, or a .md
    whose stem matches an .html in the same tree. The skill confirms.
    """
    pairs = []
    rendered = [p for p in docs_dir.rglob("*") if p.suffix.lower() in RENDERED_EXTS]
    for html in rendered:
        stem = html.stem.lower()
        source = None
        for cand in html.parent.rglob("*"):
            if cand.suffix.lower() in {".yaml", ".yml", ".json", ".md"} and (
                cand.stem.lower() in {stem, "openapi", "index"} or stem in cand.stem.lower()
            ):
                source = cand
                break
        pairs.append({
            "rendered": str(html.relative_to(repo_root)),
            "likely_source": str(source.relative_to(repo_root)) if source else None,
        })
    return pairs


PR_NUMBER_RE = re.compile(r"/pull/(\d+)")


def git_toplevel() -> str:
    """The current directory's git top level, or "." outside a repository."""
    try:
        res = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True)
    except OSError:
        return "."
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else "."


def capture_pr(gh: str, pr_url: str, out: Path) -> None:
    """Write pr.diff and pr.files from gh; raises RuntimeError on failure."""
    for name, extra in (("pr.diff", []), ("pr.files", ["--name-only"])):
        try:
            res = subprocess.run([gh, "pr", "diff", pr_url, *extra],
                                 capture_output=True, text=True)
        except OSError as e:
            raise RuntimeError(f"gh pr diff: {e}") from e
        if res.returncode != 0:
            raise RuntimeError(f"gh pr diff: {res.stderr.strip() or f'exit {res.returncode}'}")
        (out / name).write_text(res.stdout, encoding="utf-8")


def setup_run(args) -> int:
    """Standalone docs-drift setup: output dir, inventory file, PR capture."""
    m = PR_NUMBER_RE.search(args.pr_url)
    if not m:
        warn(f"--pr-url is not a pull request URL: {args.pr_url}")
        return 2
    if args.output_dir:
        out = Path(args.output_dir)
        out.mkdir(mode=0o700, parents=True, exist_ok=True)
    else:
        out = Path(tempfile.mkdtemp(prefix="pr-review-"))
    inventory = out / "docs-inventory.json"
    root = args.repo_root or git_toplevel()
    with open(inventory, "w", encoding="utf-8") as fh:
        rc = inventory_to(fh, root, args.docs_dir, args.adrs_dir)
    if rc:
        return rc
    # /review:review captured these already and shares them with the passes
    # running beside this one; only a standalone run fetches them.
    diff = out / "pr.diff"
    captured = not (diff.is_file() and diff.stat().st_size > 0)
    if captured:
        try:
            capture_pr(args.gh, args.pr_url, out)
        except RuntimeError as e:
            warn(str(e))
            return 1
    print(f"pr_number={m.group(1)}")
    print(f"output_dir={out.resolve()}")
    print(f"repo_root={Path(root).resolve()}")
    print(f"inventory={inventory.resolve()}")
    print(f"captured={'true' if captured else 'false'}")
    return 0


def inventory_to(stream, repo_root_arg: str, docs_rel: str, adrs_rel: str) -> int:
    repo_root = Path(repo_root_arg).resolve()
    if not repo_root.is_dir():
        warn(f"--repo-root not a directory: {repo_root}")
        return 2

    docs_dir = repo_root / docs_rel
    adrs_dir = docs_dir / adrs_rel

    docs_files = []
    if docs_dir.is_dir():
        for p in sorted(docs_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in DOC_EXTS | RENDERED_EXTS:
                docs_files.append(str(p.relative_to(repo_root)))
    else:
        warn(f"docs dir absent: {docs_dir} (inventory will be sparse)")

    adr_files, adr_index = [], []
    if adrs_dir.is_dir():
        for p in sorted(adrs_dir.iterdir()):
            if p.is_file() and ADR_FILE_RE.match(p.name):
                adr_files.append(parse_adr_file(p))
        for idx_name in ("README.md", "index.md"):
            idx = adrs_dir / idx_name
            if idx.is_file():
                adr_index = parse_index(idx)
                break

    def has(*names: str) -> str | None:
        for n in names:
            for cand in (repo_root / n, docs_dir / n):
                if cand.is_file():
                    return str(cand.relative_to(repo_root))
        return None

    out = {
        "repo_root": str(repo_root),
        "docs_dir": docs_rel,
        "docs_dir_exists": docs_dir.is_dir(),
        "docs_files": docs_files,
        "adr_files": adr_files,
        "adr_index": adr_index,
        "rendered_pairs": guess_rendered_pairs(docs_dir, repo_root) if docs_dir.is_dir() else [],
        "changelog": has("CHANGELOG.md", "CHANGELOG"),
        "readme": has("README.md", "README"),
    }
    json.dump(out, stream, indent=2)
    stream.write("\n")
    warn(f"{len(docs_files)} doc files, {len(adr_files)} ADRs, "
         f"{len(adr_index)} index rows")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(add_help=True, description="Inventory docs for drift review.")
    ap.add_argument("--repo-root")
    ap.add_argument("--docs-dir", default="docs")
    ap.add_argument("--adrs-dir", default="adrs")
    ap.add_argument("--pr-url")
    ap.add_argument("--output-dir")
    ap.add_argument("--gh", default=os.environ.get("REVIEW_GH") or "gh", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.output_dir and not args.pr_url:
        warn("--output-dir needs --pr-url")
        return 2
    if args.pr_url:
        return setup_run(args)
    return inventory_to(sys.stdout, args.repo_root or ".", args.docs_dir, args.adrs_dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
