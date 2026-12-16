/** Only sidecar events can mark inference complete. History has no synthetic run. */
export type RankingSummary = {
  lead_checks?: {
    candidates: number
    supported: number
    ranked?: number
    lead_version?: string | null
    reasons?: Record<string, number>
  }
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

export function summarizeRanking(flow: RankingFlow, analyzing: boolean, complete: boolean, expected = 0) {
  const projects = Object.values(flow)
  const running = projects.includes("running")
  const done = projects.filter((p): p is RankingSummary => p !== "running")
  const textUnavailable = done.filter(p => p.status === "unavailable").length
  const checks = done.flatMap(p => p.lead_checks ? [p.lead_checks] : [])
  // A missing model only blocks comparisons that need multiple peers.
  const leadUnavailable = checks.reduce((sum, p) => sum + (p.reasons?.lead_unavailable ?? 0), 0)
  const incomplete = complete && expected > done.length
  const partial = incomplete || !!textUnavailable || !!leadUnavailable || checks.length < done.length
  const ranked = done.reduce((sum, p) => sum + p.ranked, 0)
  const different = done.reduce((sum, p) => sum + p.different, 0)
  const missing = done.reduce((sum, p) => sum + (p.missing_target ?? 0), 0)
  const elapsed = Math.round(done.reduce((sum, p) => sum + p.elapsed_ms, 0))
  const candidates = checks.reduce((sum, p) => sum + p.candidates, 0)
  const supported = checks.reduce((sum, p) => sum + p.supported, 0)
  // An older sidecar can report local support without a separate direction count.
  const leadRanked = checks.some(p => p.candidates && p.ranked == null) || !checks.length
    ? null : checks.reduce((sum, p) => sum + (p.ranked ?? 0), 0)
  const wait = running ? (analyzing ? "正在核对" : "核对中断") : complete ? "未收到结果" : "等待候选"
  const state = running ? (analyzing ? "正在排序" : "排序中断")
    : !done.length ? wait
    : textUnavailable === done.length && !checks.length ? "模型不可用"
    : textUnavailable || leadUnavailable || incomplete ? "部分完成"
    : candidates ? `端口核对 ${candidates} 项` : ranked ? `已排序 ${ranked} 组` : "无可排序组"
  const text = !done.length ? wait : textUnavailable === done.length ? "模型不可用"
    : [ranked ? `已排序 ${ranked} 组` : "无多选文字", textUnavailable && "部分不可用"].filter(Boolean).join(" · ")
  const lead = !done.length ? wait : !checks.length ? "未提供数据"
    : leadUnavailable && !leadRanked ? `模型不可用 · ${leadUnavailable} 项`
    : !candidates ? "无候选端口"
    : [leadRanked === null ? "未提供次数" : leadRanked ? `已比较 ${leadRanked} 项` : "无多选比较",
      leadUnavailable && `${leadUnavailable} 项不可用`].filter(Boolean).join(" · ")
  const local = !done.length ? wait : !checks.length ? "未提供端口数据"
    : [incomplete || checks.length < done.length || running ? "部分项目" : "",
      candidates ? `局部吻合 ${supported} / ${candidates} 项` : "无候选端口"].filter(Boolean).join(" · ")
  return {
    active: analyzing && running,
    finished: !running && !!done.length && !partial,
    received: done.length, partial, state, text, lead, local,
    detail: candidates ? `局部证据吻合 ${supported} 项 · 文字排序 ${ranked} 组` : done.length && done.length > textUnavailable
      ? [`分歧 ${different}`, `未定位 ${missing}`, `${elapsed} ms`].join(" · ")
      : "引线方向 · 端子标注",
    versions: [...new Set(done.flatMap(p => [p.version, p.lead_checks?.lead_version].filter(Boolean)))].join(" / "),
    textVersion: [...new Set(done.map(p => p.version).filter(Boolean))].join(" / "),
    leadVersion: [...new Set(checks.map(p => p.lead_version).filter(Boolean))].join(" / "),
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
