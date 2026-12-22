import { expect, mock, test } from 'claude-code/testing'

import {
  applyStatus,
  clock,
  outDirOf,
  parsePassOutput,
  passLabel,
  prLabel,
  programStage,
  seconds,
  stageOf,
} from './progress'
import type { ReviewRun } from '../types'

const PANE = {
  plugin: 'review',
  component: 'Pane',
  requestId: 'review-progress',
  props: {
    title: 'Review progress',
    isFocused: false,
    bodyColumns: 44,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

const URL = 'https://github.com/acme/widgets/pull/42'
const OUT = '/tmp/pr-review-42-1a2b3c4d'
const OK = '{"type":"result","subtype":"success","is_error":false,"duration_ms":61000}'
const BIN = '/Users/me/.claude/plugins/cache/x/review/0.18.0/scripts/review-pipeline'
const ON = { options: { progressPane: true } }
const PASSES = [
  ...['logic', 'contracts', 'reliability', 'security', 'tests'].map((slug, i) => ({
    name: `panelist-${i + 1}-${slug}`,
    model: 'sonnet',
  })),
  { name: 'docs-drift', model: 'haiku' },
  { name: 'conventions', model: 'sonnet' },
]

test('a review run follows the pipeline files through its stages', ON, async ($, on) => {
  const time = mock.clock(on)
  const files: Record<string, string> = {}
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('tool.call', () => ({ result: {} }))
  on('fs.read', (_, e) => {
    const text = files[e.path]
    if (text === undefined) throw new Error('ENOENT')
    return { value: text }
  })
  on('fs.list', (_, e) => ({
    value: Object.keys(files)
      .filter(p => p.startsWith(`${e.path}/`))
      .map(p => ({ name: p.slice(`${e.path}/`.length), kind: 'file', size: 1, mtimeMs: 1, isLink: false })),
  }))

  await $.tool.call({ tool: 'Skill', skill: 'review:review', args: URL })
  await $.tool.call({ tool: 'Bash', command: `${BIN} init --pr-url ${URL}` })
  await $.tool.call({ tool: 'Bash', command: `${BIN} start --out-dir ${OUT} --pr 42 --model m` })

  files[`${OUT}/run-status.json`] = JSON.stringify({ state: 'running', stage: 'passes', passes: PASSES })
  await time.advance(1000)
  files[`${OUT}/sessions/panelist-1-logic.json`] = OK
  files[`${OUT}/sessions/conventions.json`] = '{"subtype":"error_max_turns","is_error":true}'
  await time.advance(1000)

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect(await ui.find({ type: 'Text', text: /acme\/widgets#42/ })).toBeDefined()
    expect((await ui.find({ type: 'Text', text: /Render prompts/ }))?.text).toContain('✓')
    expect((await ui.find({ type: 'Text', text: /Review passes/ }))?.text).toBe('◉ Review passes')
    expect(await ui.find({ type: 'Text', text: /^2\/7$/ })).toBeDefined()
    expect((await ui.find({ type: 'Text', text: /✓ Logic/ }))?.text).toContain('· sonnet')
    expect(await ui.find({ type: 'Text', text: /✗ Conventions/ })).toBeDefined()
    expect(await ui.find({ type: 'Text', text: /^1m01s$/ })).toBeDefined()
    await ui.unmount()
  }

  files[`${OUT}/run-status.json`] = '{"state":"done","stage":"payload"}'
  await time.advance(1000)
  await $.tool.call({ tool: 'Bash', command: `python3 -I x/findings_ledger.py build --pr-url ${URL}` })
  await $.tool.call({ tool: 'Bash', command: `python3 -I x/review_formatter.py --post --payload ${OUT}/p.json` })
  await $.tool.call({ tool: 'Bash', command: `${BIN} end --pr-url ${URL}` })

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /^✓ \d+:\d\d$/ })).toBeDefined()
  expect((await ui.find({ type: 'Text', text: /Post review/ }))?.text).toMatch(/✓ Post review/)
  expect((await ui.find({ type: 'Text', text: /Judge/ }))?.text).toMatch(/– Judge/)
  expect(await ui.find({ type: 'Text', text: /^9\/9$/ })).toBeDefined()
  await ui.unmount()
})

test('a failed program marks the run failed where it stopped', ON, async ($, on) => {
  const time = mock.clock(on)
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('tool.call', () => ({ result: {} }))
  on('fs.read', () => ({ value: '{"state":"failed","stage":"candidates","error":"no candidates file"}' }))
  on('fs.list', () => ({ value: [] }))

  await $.tool.call({ tool: 'Skill', skill: 'review:review', args: URL })
  await $.tool.call({ tool: 'Bash', command: `${BIN} start --out-dir '${OUT}' --pr 42 --model m` })
  await time.advance(1000)

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Number candidates/ }))?.text).toBe('✗ Number candidates')
  expect(await ui.find({ type: 'Text', text: /no candidates file/ })).toBeDefined()
  await ui.unmount()
})

test('a typed /review:review opens the pane and starts the run', ON, async ($, on) => {
  let opened = false
  on('ui.open', () => ((opened = true), { value: { isPlaced: true } }))
  on('command.run', () => ({ text: '' }))

  await $.command.run({ command: 'review:review', args: URL } as Parameters<typeof $.command.run>[0])

  expect(opened).toBe(true)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /acme\/widgets#42/ })).toBeDefined()
  expect((await ui.find({ type: 'Text', text: /Set up/ }))?.text).toBe('◉ Set up & capture PR')
  await ui.unmount()
})

test('calls outside a review leave the pane empty', ON, async ($, on) => {
  on('tool.call', () => ({ result: {} }))

  await $.tool.call({ tool: 'Bash', command: `${BIN} start --out-dir ${OUT} --pr 1 --model m` })

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text' }))?.text).toMatch(/No review run yet/)
  await ui.unmount()
})

test('a subagent call does not move the stage', ON, async ($, on) => {
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('tool.call', () => ({ result: {} }))

  await $.tool.call({ tool: 'Skill', skill: 'review:review', args: URL })
  await $.tool.call({ tool: 'Bash', command: `${BIN} start --out-dir ${OUT}`, agentId: 'sub' })

  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /Set up/ }))?.text).toBe('◉ Set up & capture PR')
  await ui.unmount()
})

test('helpers', async () => {
  expect(prLabel(URL)).toBe('acme/widgets#42')
  expect(prLabel('acme/widgets#7')).toBe('acme/widgets#7')
  expect(prLabel(undefined)).toBe('PR')
  expect(seconds(0, 5_400)).toBe('5s')
  expect(seconds(0, 125_000)).toBe('2m05s')
  expect(clock(72_000)).toBe('1:12')
  expect(outDirOf(`x start --out-dir ${OUT} --pr 1`)).toBe(OUT)
  expect(outDirOf(`x start --out-dir "/a b" --pr 1`)).toBe('/a b')
  expect(outDirOf('x start')).toBeUndefined()
  expect(stageOf({ tool: 'Bash', command: 'python3 -I x/reviewbench.py emit --payload p', tool_use_id: 't' })).toBe('post')
  expect(stageOf({ tool: 'Bash', command: 'x/review_formatter.py --dry-run', tool_use_id: 't' })).toBeUndefined()
  expect(stageOf({ tool: 'Read', file_path: '/a', tool_use_id: 't' })).toBeUndefined()
  expect(programStage('3 windows')).toEqual({ id: 'passes', windows: 3 })
  expect(programStage('windows')).toEqual({ id: 'prompts' })
  expect(programStage('merge')).toEqual({ id: 'payload' })
  expect(programStage('judge')).toEqual({ id: 'judge' })
  expect(programStage(undefined)).toEqual({})
  expect(parsePassOutput(`warning: x\n${OK}\n`)).toEqual({ ok: true, durationMs: 61000 })
  expect(parsePassOutput('')).toEqual({ ok: false })
  expect(passLabel('panelist-3-reliability')).toBe('Reliability')
  expect(passLabel('docs-drift')).toBe('Docs drift')
  expect(parsePassOutput('{not json')).toEqual({ ok: false })
})

test('windowed runs show a window count and no per-pass rows', async () => {
  const r: ReviewRun = { pr: 'p', stage: 'prompts', passes: [], enteredAt: {}, startedAt: 0 }
  const next = applyStatus(r, { state: 'running', stage: '3 windows' }, {}, 5)
  expect(next.windows).toBe(3)
  expect(next.passes).toEqual([])
  expect(next.stage).toBe('passes')
})

test('off by default: a review leaves no run and the command says how to turn it on', async ($, on) => {
  let opened = false
  on('ui.open', () => ((opened = true), { value: { isPlaced: true } }))
  on('tool.call', () => ({ result: {} }))
  on('command.register', () => ({ value: { command: 'review-progress' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))

  await $.session.start({ cwd: '/', surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'Skill', skill: 'review:review', args: URL })
  const said = await $.command.run({ command: 'review-progress', args: 'demo' } as Parameters<typeof $.command.run>[0])

  expect(opened).toBe(false)
  expect(said.text).toMatch(/off.*\/config/)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /acme/ })).toBeUndefined()
  await ui.unmount()
})

test('a pass list missing from run-status.json leaves the pass rows empty', async () => {
  const r: ReviewRun = { pr: 'p', stage: 'prompts', passes: [], enteredAt: {}, startedAt: 0 }
  const next = applyStatus(r, { state: 'running', stage: 'passes' }, {}, 5)
  expect(next.stage).toBe('passes')
  expect(next.passes).toEqual([])
})
