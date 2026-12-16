/** Only sidecar events can mark inference complete. History has no synthetic run. */
export type RankingSummary = {
  lead_checks?: { candidates: number; supported: number; lead_version?: string }
  status: "complete" | "no_candidates" | "unavailable"
  supervision?: "reciprocal_cad"
  anchors?: number
  terminal_ports?: number
  physical_anchors?: number
  no_reference?: number
  dense?: number
  multi_lead?: number
  missing_symbols?: number
  ambiguous?: number
  review_items?: number
  no_reference_items?: number
  tied_items?: number
  local_items?: number
  display_instances?: number
  anchored_displays?: number
  symbol_items?: number
  unranked_symbol_items?: number
  multi_lead_items?: number
  multi_view?: number
  view_changed?: number
  view_changed_items?: number
  ranked: number
  agreed: number
  different: number
  missing_target?: number
  single?: number
  crowded?: number
  tied?: number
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

export function summarizeRanking(flow: RankingFlow, analyzing: boolean, complete: boolean) {
  const projects = Object.values(flow)
  const running = projects.includes("running")
  const done = projects.filter((p): p is RankingSummary => p !== "running")
  const skipped = done.filter(p => p.status === "unavailable").length
  const ranked = done.reduce((sum, p) => sum + p.ranked, 0)
  const different = done.reduce((sum, p) => sum + p.different, 0)
  const missing = done.reduce((sum, p) => sum + (p.missing_target ?? 0), 0)
  const elapsed = Math.round(done.reduce((sum, p) => sum + p.elapsed_ms, 0))
  const candidates = done.reduce((sum, p) => sum + (p.lead_checks?.candidates ?? 0), 0)
  const supported = done.reduce((sum, p) => sum + (p.lead_checks?.supported ?? 0), 0)
  const state = running ? (analyzing ? "正在排序" : "排序中断")
    : !done.length ? (complete ? "未收到结果" : "等待候选")
    : skipped === done.length ? "模型不可用" : skipped ? "部分完成"
    : candidates ? `端口核对 ${candidates} 项` : ranked ? `已排序 ${ranked} 组` : "无可排序组"
  return {
    active: analyzing && running,
    finished: !running && !!ranked && !skipped,
    state,
    detail: candidates ? `局部证据吻合 ${supported} 项 · 文字排序 ${ranked} 组` : done.length && done.length > skipped
      ? [`分歧 ${different}`, `未定位 ${missing}`, `${elapsed} ms`].join(" · ")
      : "引线方向 · 端子标注",
    versions: [...new Set(done.flatMap(p => [p.version, p.lead_checks?.lead_version].filter(Boolean)))].join(" / "),
  }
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
