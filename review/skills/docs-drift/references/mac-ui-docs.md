# Fetching mac-ui's live docs

mac-ui (`@vlognow/mac-ui`) is a fast-moving Web Components framework whose repo
is named by the `MAC_UI_REF_REPO` environment variable, default `vlognow/mac-ui`. Its docs — not this skill — are the
authority, so fetch them at HEAD when a PR touches `mac-*` components or
`docs/adrs/` inside a mac-ui repo. The repo may be private, so use `gh api`
(WebFetch can't read it).

## Entry point: the Reading Authority table

The repo root `CLAUDE.md` lists the authoritative sources in priority order.
Fetch it first and follow it:

Find the repo first. `printenv` prints the variable, or exits 1 when it is
unset — then use `vlognow/mac-ui`:

```bash
printenv MAC_UI_REF_REPO
```

Then fetch each file raw, with the repo written out in place of
`<MAC_UI_REF_REPO>` and the path within it in place of `<PATH>`:

```bash
gh api repos/<MAC_UI_REF_REPO>/contents/CLAUDE.md -H 'Accept: application/vnd.github.raw'
```

One simple command per file: a session isolated in a worktree refuses shell
functions, pipes and variable expansion, and the raw media type makes the
`base64 -d` step unnecessary.

## Docs that matter for drift/completeness review

From the table, fetch:

- the repo's own ADR set, for the ADR cross-checks in Step 4 when reviewing the
  mac-ui repo itself;
- the behavior spec (component patterns, events, a11y, anti-patterns);
- the per-component docs index and each referenced `mac-{name}` doc (slots,
  attributes, events, CSS parts).

## How to use them here

1. From the diff, collect the set of `mac-*` component names referenced.
2. Fetch the per-component doc for each and the behavior spec.
3. When a repo's own docs (README, usage guide) describe a component's API,
   verify that claim against the fetched component doc — a renamed slot,
   attribute, or event that the consuming repo's docs still document the old way
   is drift class #1/#2.

> This skill checks *documentation* drift. Auditing changed `.ts` source against
> the Violation Catalog is not done by this skill, and no other skill in this
> plugin does it now.
