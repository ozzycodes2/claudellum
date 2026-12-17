export type StageId =
  | 'setup'
  | 'prompts'
  | 'passes'
  | 'candidates'
  | 'coordinator'
  | 'judge'
  | 'payload'
  | 'ledger'
  | 'post'

export type PassStatus = 'running' | 'done' | 'failed'

export type Pass = {
  // The pipeline's session name, which names its `sessions/<id>.json`.
  id: string
  label: string
  model: string
  status: PassStatus
  startedAt: number
  endedAt?: number
}

export type ReviewRun = {
  pr: string
  stage: StageId
  passes: Pass[]
  // When each stage was entered; a stage the run skipped has none.
  enteredAt: Partial<Record<StageId, number>>
  startedAt: number
  // The pipeline's session directory, from `review-pipeline start --out-dir`.
  outDir?: string
  // Set when the PR's review context is split into windows, each with its own passes.
  windows?: number
  failed?: string
  endedAt?: number
}

declare module 'claude-code' {
  interface PluginState {
    review: {
      progressRun: Shaped<ReviewRun | null>
      progressTick: Shaped<number>
    }
  }
}
