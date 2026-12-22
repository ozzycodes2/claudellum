import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, ToolCallInput } from 'claude-code'

import type { Pass, ReviewRun, StageId } from '../types'

// The progress pane, off unless the `progressPane` option is on. It follows
// /review:review through the skill's own Bash calls and, once
// `review-pipeline start` names the session directory, through the files the
// detached pipeline writes there: run-status.json (stage and pass list; see
// runStatus in pipeline/runner.go) and sessions/<pass>.json, one per finished
// pass.

const PANE = 'review-progress'
const OPEN = { id: PANE, title: 'Review progress', columns: 44, backgroundColor: 'transparent' } as const

// Change the tag when ReviewRun's fields change: it declines what an earlier
// version stored, which outlives a reload.
const run = atom({ plugin: 'review', key: 'progressRun' } as const, null as ReviewRun | null, {
  shape: 'run-1',
})

// Written once a second while a run is active, so the clock in the pane moves.
const tick = atom({ plugin: 'review', key: 'progressTick' } as const, 0, { shape: 'tick-1' })
let ticker: { cancel(): void } | undefined

const STAGES: { id: StageId; label: string }[] = [
  { id: 'setup', label: 'Set up & capture PR' },
  { id: 'prompts', label: 'Render prompts' },
  { id: 'passes', label: 'Review passes' },
  { id: 'candidates', label: 'Number candidates' },
  { id: 'coordinator', label: 'Coordinator · opus' },
  { id: 'judge', label: 'Judge · sonnet' },
  { id: 'payload', label: 'Build payload' },
  { id: 'ledger', label: 'Persist findings ledger' },
  { id: 'post', label: 'Post review' },
]

// The coordinator runs only when there are candidates, the judge only when
// the coordinator dropped any.
const SKIPPABLE: StageId[] = ['coordinator', 'judge']

export type ProgramStatus = {
  state?: string
  stage?: string
  error?: string
  passes?: { name: string; model: string }[]
}
export type PassResult = { ok: boolean; durationMs?: number }

const indexOf = (id: StageId) => STAGES.findIndex(s => s.id === id)
const labelOf = (id: StageId) => STAGES[indexOf(id)]?.label ?? id
const isActive = (r: ReviewRun | null): r is ReviewRun => !!r && !r.endedAt
const ignore = () => {}

export function prLabel(args: string | undefined): string {
  const m = args?.match(/github\.com\/([^/\s]+\/[^/\s]+)\/pull\/(\d+)/)
  if (m) return `${m[1]}#${m[2]}`
  return args?.trim().split(/\s+/)[0] || 'PR'
}

export function clock(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000))
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`
}

export function seconds(from: number, to: number): string {
  const s = Math.max(0, Math.round((to - from) / 1000))
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s`
}

// `panelist-1-logic` reads as `Logic`, `docs-drift` as `Docs drift`.
export function passLabel(name: string): string {
  const words = name.replace(/^panelist-\d+-/, '').replace(/-/g, ' ')
  return words.charAt(0).toUpperCase() + words.slice(1)
}

export function outDirOf(command: string): string | undefined {
  const m = command.match(/--out-dir\s+(?:'([^']+)'|"([^"]+)"|(\S+))/)
  return m ? (m[1] ?? m[2] ?? m[3]) : undefined
}

// The stage a main-loop tool call of the orchestrator opens, if any.
export function stageOf(e: ToolCallInput): StageId | undefined {
  if (e.tool !== 'Bash') return undefined
  if (/review-pipeline\s+start\b/.test(e.command)) return 'prompts'
  if (e.command.includes('findings_ledger.py')) return 'ledger'
  if (e.command.includes('review_formatter.py') && e.command.includes('--post')) return 'post'
  if (/reviewbench\.py\s+emit\b/.test(e.command)) return 'post'
  return undefined
}

// Maps run-status.json's `stage` onto the pane's stages.
export function programStage(stage: string | undefined): { id?: StageId; windows?: number } {
  const w = stage?.match(/^(\d+) windows$/)
  if (w) return { id: 'passes', windows: Number(w[1]) }
  switch (stage) {
    case 'windows':
    case 'prompts':
      return { id: 'prompts' }
    case 'passes':
    case 'candidates':
    case 'coordinator':
    case 'judge':
    case 'payload':
      return { id: stage }
    case 'merge':
      return { id: 'payload' }
    default:
      return {}
  }
}

// A pass's session file holds `claude -p --output-format json` output; its
// last JSON line is the result.
export function parsePassOutput(text: string): PassResult {
  const lines = text.trim().split('\n').reverse()
  for (const line of lines) {
    const l = line.trim()
    if (!l.startsWith('{')) continue
    try {
      const res = JSON.parse(l) as { is_error?: boolean; subtype?: string; duration_ms?: number }
      const ok = !res.is_error && (!res.subtype || res.subtype === 'success')
      return { ok, durationMs: res.duration_ms }
    } catch {
      continue
    }
  }
  return { ok: false }
}

export function advanceRun(r: ReviewRun, to: StageId, now: number): ReviewRun {
  if (indexOf(to) <= indexOf(r.stage)) return r
  return { ...r, stage: to, enteredAt: { ...r.enteredAt, [to]: now } }
}

// Folds one reading of the program's files into the run.
export function applyStatus(
  r: ReviewRun,
  st: ProgramStatus | undefined,
  results: Record<string, PassResult>,
  now: number,
): ReviewRun {
  let next = r
  const m = programStage(st?.stage)
  if (m.windows) next = { ...next, windows: m.windows }
  if (m.id) next = advanceRun(next, m.id, now)

  if (next.passes.length === 0 && !next.windows && st?.passes?.length) {
    const startedAt = next.enteredAt.passes ?? now
    next = {
      ...next,
      passes: st.passes.map(p => ({
        id: p.name,
        label: passLabel(p.name),
        model: p.model,
        status: 'running',
        startedAt,
      })),
    }
  }

  if (Object.keys(results).length > 0) {
    next = {
      ...next,
      passes: next.passes.map((p): Pass => {
        const res = p.status === 'running' ? results[p.id] : undefined
        if (!res) return p
        const endedAt = res.durationMs ? p.startedAt + res.durationMs : now
        return { ...p, status: res.ok ? 'done' : 'failed', endedAt }
      }),
    }
  }

  if (st?.state === 'done') next = advanceRun(next, 'ledger', now)
  if (st?.state === 'failed') next = { ...next, failed: st.error || 'review program failed', endedAt: now }
  return next
}

async function readProgram(
  $: EngineInterface,
  r: ReviewRun,
): Promise<{ st?: ProgramStatus; results: Record<string, PassResult> }> {
  const dir = r.outDir ?? ''
  const st = await $.fs
    .read(`${dir}/run-status.json`)
    .then(text => JSON.parse(text) as ProgramStatus)
    .catch(() => undefined)
  const results: Record<string, PassResult> = {}
  const running = new Set(r.passes.filter(p => p.status === 'running').map(p => `${p.id}.json`))
  if (running.size === 0) return { st, results }
  const entries = await $.fs.list(`${dir}/sessions`).catch(() => [])
  for (const entry of entries) {
    if (!running.has(entry.name)) continue
    const text = await $.fs.read(`${dir}/sessions/${entry.name}`).catch(() => '')
    results[entry.name.replace(/\.json$/, '')] = parsePassOutput(text)
  }
  return { st, results }
}

async function setRun($: EngineInterface, change: (r: ReviewRun) => ReviewRun): Promise<void> {
  let stage: StageId | undefined
  let ended = false
  await update($, run, (r): ReviewRun | null => {
    if (!isActive(r)) return r
    const next = change(r)
    if (next.stage !== r.stage) stage = next.stage
    ended = !!next.endedAt
    return next
  })
  if (ended) $.ui.status(undefined)
  else if (stage) $.ui.status(`review: ${labelOf(stage)}`)
}

async function onTick($: EngineInterface): Promise<void> {
  const r = await read($, run)
  if (!isActive(r)) {
    ticker?.cancel()
    ticker = undefined
    return
  }
  if (r.outDir && indexOf(r.stage) < indexOf('ledger')) {
    const { st, results } = await readProgram($, r)
    await setRun($, cur => applyStatus(cur, st, results, Date.now()))
  }
  await update($, tick, n => n + 1)
}

async function start($: EngineInterface, pr: string): Promise<void> {
  const now = Date.now()
  const fresh: ReviewRun = { pr, stage: 'setup', passes: [], enteredAt: { setup: now }, startedAt: now }
  await update($, run, () => fresh)
  $.ui.status(`review: ${labelOf('setup')}`)
  void $.ui.open(OPEN)
  ticker?.cancel()
  ticker = $.clock.every(1000, () => onTick($).catch(ignore))
}

async function onOrchestratorCall($: EngineInterface, e: ToolCallInput): Promise<StageId | undefined> {
  const stage = stageOf(e)
  if (!stage || !isActive(await read($, run))) return undefined
  const outDir = e.tool === 'Bash' && stage === 'prompts' ? outDirOf(e.command) : undefined
  await setRun($, r => advanceRun(outDir ? { ...r, outDir } : r, stage, Date.now()))
  return stage
}

async function finish($: EngineInterface): Promise<void> {
  await setRun($, r => ({ ...r, endedAt: Date.now() }))
}

// One step of a scripted run, fed through the same fold as a real one, so the
// pane can be seen without a PR; false once the script is over.
async function demoStep($: EngineInterface, step: number): Promise<boolean> {
  const now = Date.now()
  const fold = (st: ProgramStatus, results: Record<string, PassResult> = {}) =>
    setRun($, r => applyStatus(r, st, results, now))
  const order = [
    'docs-drift',
    'panelist-5-tests',
    'conventions',
    'panelist-4-security',
    'panelist-2-contracts',
    'panelist-3-reliability',
    'panelist-1-logic',
  ]

  const passes = order.map(name => ({ name, model: name === 'docs-drift' ? 'haiku' : 'sonnet' })).sort((a, b) =>
    a.name.localeCompare(b.name),
  )

  if (step === 0) await setRun($, r => advanceRun(r, 'prompts', now))
  else if (step === 1) await fold({ state: 'running', stage: 'passes', passes })
  else if (step < 2 + order.length) {
    const id = order[step - 2] ?? ''
    const res: PassResult = id === 'conventions' ? { ok: false } : { ok: true, durationMs: step * 1500 }
    await fold({ state: 'running', stage: 'passes', passes }, { [id]: res })
  } else if (step === 9) await fold({ state: 'running', stage: 'candidates' })
  else if (step === 10) await fold({ state: 'running', stage: 'coordinator' })
  else if (step === 12) await fold({ state: 'running', stage: 'judge' })
  else if (step === 13) await fold({ state: 'running', stage: 'payload' })
  else if (step === 14) await fold({ state: 'done' })
  else if (step === 15) await setRun($, r => advanceRun(r, 'post', now))
  else if (step === 16) await finish($)
  else if (step > 16) return false
  return true
}

async function demo($: EngineInterface): Promise<void> {
  await start($, 'demo/widgets#42')
  let step = 0
  const timer = $.clock.every(1500, async () => {
    const more = await demoStep($, step++).catch(() => false)
    if (!more) timer.cancel()
  })
}

const OFF_TEXT =
  'The review progress pane is off. Turn on "Review progress pane" for the review plugin in /config.'

export const register: Register = (on, options) => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'review-progress',
      description: 'Show the progress of the current /review:review run ("demo" plays a simulated one)',
    })

    return next(e)
  })

  // Off, the pane hooks nothing a review passes through; the command stays so
  // the option can be found.
  if (options.progressPane !== true) {
    on('command.run', { command: 'review-progress' }, async () => ({ text: OFF_TEXT }))
    return
  }

  on('command.run', { command: 'review-progress' }, async ($, e) => {
    if (e.args.trim() === 'demo') {
      await demo($)
      return { text: 'Playing a simulated review in the Review progress pane.' }
    }
    await $.ui.open(OPEN)

    return { text: 'Review progress pane opened.' }
  })

  // Bookkeeping failures are swallowed: the pane must never block the review.
  // A typed /review:review runs as a command; the model's own invocation runs
  // through the Skill tool. Each start only one of them.
  on('command.run', { command: 'review:review' }, async ($, e, next) => {
    await start($, prLabel(e.args)).catch(ignore)
    return next(e)
  })

  on('tool.call', async ($, e, next) => {
    if (e.agentId) return next(e)

    if (e.tool === 'Skill' && e.skill === 'review:review') {
      await start($, prLabel(e.args)).catch(ignore)
      return next(e)
    }
    if (e.tool === 'Bash' && /review-pipeline\s+end\b/.test(e.command)) {
      const ran = await next(e)
      await finish($).catch(ignore)
      return ran
    }

    await onOrchestratorCall($, e).catch(ignore)
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const r = await read($, run)
    await read($, tick)

    if (!r) {
      return (
        <Text color="inactive">
          No review run yet. Start one with /review:review, or try /review-progress demo.
        </Text>
      )
    }

    const now = r.endedAt ?? Date.now()
    const current = r.endedAt && !r.failed ? STAGES.length : indexOf(r.stage)
    const settled = r.passes.filter(p => p.status !== 'running').length
    const anyFailed = r.passes.some(p => p.status === 'failed')
    const accent = r.failed ? 'error' : 'warning'

    const durationOf = (i: number): string => {
      const id = STAGES[i]?.id
      const from = id && r.enteredAt[id]
      if (!from) return ''
      const to = STAGES.slice(i + 1).map(s => r.enteredAt[s.id]).find(t => t !== undefined) ?? r.endedAt
      return to === undefined ? '' : seconds(from, to)
    }

    const passRows = (inBox: boolean) =>
      r.passes.map((p, i) => {
        const last = i === r.passes.length - 1
        const color = p.status === 'done' ? 'success' : p.status === 'failed' ? 'error' : 'warning'
        const mark = p.status === 'done' ? '✓' : p.status === 'failed' ? '✗' : '●'
        return (
          <Box justifyContent="space-between">
            <Text>
              <Text color="subtle">
                {inBox ? '' : '  '}
                {last ? '└─ ' : '├─ '}
              </Text>
              <Text color={color}>{mark} </Text>
              <Text color={p.status === 'running' ? 'text' : 'subtle'}>{p.label}</Text>
              <Text color="subtle"> · {p.model}</Text>
            </Text>
            <Text color="subtle">{p.endedAt ? seconds(p.startedAt, p.endedAt) : ''}</Text>
          </Box>
        )
      })

    const bar = STAGES.map((_, i) => (
      <Text color={i < current ? 'success' : i === current ? accent : 'inactive'}>
        {i < current ? '━━━━' : i === current ? '━━──' : '────'}
      </Text>
    ))

    return (
      <Box flexDirection="column" paddingX={1}>
        <Box justifyContent="space-between">
          <Text bold>{r.pr}</Text>
          <Text color={r.failed ? 'error' : r.endedAt ? 'success' : 'warning'}>
            {r.failed ? '✗ ' : r.endedAt ? '✓ ' : ''}
            {clock(now - r.startedAt)}
          </Text>
        </Box>
        <Box justifyContent="space-between">
          <Text>{bar}</Text>
          <Text color="subtle">
            {Math.min(current, STAGES.length)}/{STAGES.length}
          </Text>
        </Box>
        <Text> </Text>
        {STAGES.map((stage, i) => {
          const isSkipped = i < current && SKIPPABLE.includes(stage.id) && !r.enteredAt[stage.id]
          const isDone = i < current && !isSkipped
          const isCurrent = i === current
          const edge =
            i === 0 ? null : (
              <Text color={i <= current ? 'success' : 'inactive'}>{i <= current ? '  │' : '  ┆'}</Text>
            )
          const count =
            stage.id !== 'passes'
              ? ''
              : r.windows
                ? `${r.windows} windows`
                : r.passes.length > 0
                  ? `${settled}/${r.passes.length}`
                  : ''

          if (isCurrent) {
            return (
              <Box flexDirection="column">
                {edge}
                <Box flexDirection="column" borderStyle="round" borderColor={accent} paddingX={1}>
                  <Box justifyContent="space-between">
                    <Text bold color={accent}>
                      {r.failed ? '✗' : '◉'} {stage.label}
                    </Text>
                    <Text color="subtle">{count}</Text>
                  </Box>
                  {stage.id === 'passes' && passRows(true)}
                  {r.failed && <Text color="error">{r.failed}</Text>}
                </Box>
              </Box>
            )
          }

          const mark = isDone ? '  ✓ ' : isSkipped ? '  – ' : '  ○ '
          return (
            <Box flexDirection="column">
              {edge}
              <Box justifyContent="space-between">
                <Text>
                  <Text color={isDone ? 'success' : 'inactive'}>{mark}</Text>
                  <Text color={isDone ? 'text' : 'inactive'}>{stage.label}</Text>
                  {isDone && count ? <Text color={anyFailed ? 'error' : 'subtle'}> {count}</Text> : null}
                </Text>
                <Text color="subtle">{isDone ? durationOf(i) : isSkipped ? 'skipped' : ''}</Text>
              </Box>
              {stage.id === 'passes' && isDone && passRows(false)}
            </Box>
          )
        })}
      </Box>
    )
  })
}
