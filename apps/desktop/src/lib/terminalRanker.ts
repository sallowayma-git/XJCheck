/** Only sidecar events can mark inference complete. History has no synthetic run. */
export type RankingSummary = {
  lead_checks?: {
    version?: string
    candidates: number
    supported: number
    ranked?: number
    lead_version?: string | null
    reasons?: Record<string, number>
  }
  status: "complete" | "no_candidates" | "unavailable"
  ranked: number
  elapsed_ms: number
  version?: string
  features?: number
  hidden?: number
  audit_eligible: false
}

export type RankingEvent =
  | { event: "ranker_started"; project_id: string }
  | { event: "ranker_finished"; project_id: string; summary: RankingSummary }

export type RankingFlow = Record<string, RankingSummary | "running">

export function updateRanking(flow: RankingFlow, event: RankingEvent): RankingFlow {
  return { ...flow, [event.project_id]: event.event === "ranker_started" ? "running" : event.summary }
}

export function summarizeRanking(flow: RankingFlow, analyzing: boolean, complete: boolean, expected = 0) {
  const projects = Object.values(flow)
  const running = projects.includes("running")
  const done = projects.filter((p): p is RankingSummary => p !== "running")
  const checks = done.flatMap(p => p.lead_checks ? [p.lead_checks] : [])
  const partial = (complete && expected > done.length) || checks.length < done.length
    || done.some(s => s.status === "unavailable") || checks.some(s => s.ranked == null)
  const count = checks.reduce((n, c) => n + (c.ranked ?? 0), 0)
  const state = running ? (analyzing ? "正在核对" : "核对中断")
    : !done.length ? (complete ? "未收到结果" : "等待候选")
    : partial ? "统计不完整" : `网络介入 ${count} 项`
  return { active: analyzing && running, finished: !running && !!done.length && !partial,
    received: done.length, partial, state, local: state }
}

export function networkOutcome(results: Array<{ intervened: number; solved: number; manual: number } | undefined>) {
  if (!results.length) return
  let count = 0, solved = 0, manual = 0
  for (const row of results) {
    if (!row || ![row.intervened, row.solved, row.manual].every(n => Number.isSafeInteger(n) && n >= 0)
      || row.solved + row.manual !== row.intervened) return
    count += row.intervened
    solved += row.solved
    manual += row.manual
  }
  return `网络介入 ${count} 项 · 解决 ${solved} 项 · 留给人工 ${manual} 项`
}

type Suggestion = {
  subject: "terminal" | "peer"
  lead_count?: number
  local_pin?: boolean
  shared_display?: boolean
  symbol_display?: boolean
  pin_slots?: "absent" | "zero"
  audit_eligible: false
  training_eligible: false
}

type ModelResult = { model: string; size: number } & (
  | { status: "single_reference"; native: string; native_handle: string }
  | { status: "missing_target"; native?: string; native_handle?: string; distance?: number }
  | { status: "tied"; native: string; native_handle: string; candidates: Array<{ value: string; handle: string }> }
  | { status: "ranked"; native: string; native_handle: string; top: string; top_handle: string;
      view_count?: number; other_markers?: string[]; view_changed?: boolean; individual_top?: string;
      individual_top_handle?: string; individual_tied?: boolean;
      native_rank: number; agrees: boolean; opposite_owner?: string }
)

export type LabelRanking = Suggestion & (ModelResult | {
  status: "verified_reference"
  native: string
  native_handle: string
  distance: number
} | {
  status: "no_reference"
  reason: "missing_label" | "shared_label" | "unverified_reference"
  local_pin?: false
  symbol_display?: false
} | {
  status: "symbol_reference"
  symbol_display: true
  native: string
  native_handle: string
})

export const referenceGapLabels = {
  missing_label: "没有找到原生标签引用",
  shared_label: "多个图块共用同一标注",
  unverified_reference: "文字与针脚的对应关系尚未核实",
}

export function rankingSubject(result: LabelRanking): string {
  const label = result.symbol_display ? "图块标注" : result.local_pin ? "局部针号"
    : result.subject === "peer" ? "标注" : "端子标注"
  return result.subject === "peer" ? "直连对端" + label : label
}
