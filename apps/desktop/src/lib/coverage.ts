import type { LabelRanking, RankingSummary } from "./terminalRanker"

export const coverageLabels: Record<string, string> = {
  candidate: "候选端口",
  connected_unresolved: "接线关系待确认",
  review_only: "待复核关系",
  project_relation: "项目关系",
  local_only: "仅局部关系",
  audit_only: "仅内部记录",
  explicit_reserve: "明确备用",
  unknown: "未确定",
}

export const actionLabels = {
  confirm: "确认",
  duplicate: "已识别重复",
  reject: "误识别",
  correct: "纠正",
  uncertain: "存疑",
  undo: "撤回",
}

export const contactLabels = { confirmed: "接线正确", rejected: "接线错误", uncertain: "接线存疑" }
export const reasonLabels: Record<string, string> = {
  PROJECT_REPEATED_PORT_SLOT: "同结构图块在相同位置反复出现接线",
  APPROVED_SYMBOL_PORT: "匹配已审核的图块端口定义",
  TARGET_WIRE_GEOMETRY_VERIFIED: "线端位置和方向吻合",
  TARGET_WIRE_UNOBSERVED: "未见匹配的线端",
  TARGET_WIRE_AMBIGUOUS: "附近有竞争图元，接触不唯一",
  no_production_relation_for_contact: "接触尚未建立项目关系",
  no_production_relation_for_wire: "线段尚未建立项目关系",
  wire_contact_source_missing: "缺少接触来源",
  no_verified_wire_contact: "未验证接触",
  wire_geometry_unconfirmed: "导线几何待确认",
  line_group_only: "仅见线组记录",
  pair_physical_port_contact_unverified: "配对未验证端口接触",
  endpoint_identity_missing: "有接线记录未能同时确定两端编号",
  unresolved_endpoint_identity: "相关原生记录中有端点编号未确定",
  unresolved_pin_text: "未找到独立的针号文字",
  nonreciprocal_pin: "针号缺少双向引用",
  end_unresolved: "原生接线记录中有端点未能定位",
  not_two_ends: "原生记录未能给出唯一的一对端点",
  missing_label_reference: "相关端点缺少标签引用",
  cross_page_end: "另一端需跨页核对",
  same_logical_identity_other_contact: "同一编号对应另一个接点",
  self_connection: "两端指向同一端子",
  sheet_not_audited: "本页未纳入接线校验",
  symb2_slot_missing: "原生记录缺少对应的针脚位置",
  numeric_candidate_owned_by_nearer_sw_wire: "相邻导线已有更近的数字标注匹配",
}

export type CoverageRun = { projectId: string; runId: string }
export type CoverageQuery = {
  kind: string
  sheetId: string
  statusFilter: string
  decisionFilter: string
  search: string
  limit: number
  offset: number
}
export const initialCoverageQuery: CoverageQuery = {
  kind: "", sheetId: "", statusFilter: "", decisionFilter: "", search: "", offset: 0, limit: 50,
}

export const candidateViews = {
  pending: "需要判断", automatic: "自动核实", human: "人工已处理", attached: "关联告警", all: "全部候选", diagnostic: "诊断",
}

export const diagnostics = {
  no_lead: "无唯一引线", agree: "去向一致，依据不足", unnumbered: "直达无编号针脚",
  record: "有记录，图面未走通", no_record: "无可用记录", unknown: "未知形态",
}

export const defaultReviewQuery: CoverageQuery = {
  ...initialCoverageQuery, kind: "port", statusFilter: "candidate", decisionFilter: "candidate_pending",
}

export const reviewReasons: Record<string, string> = {
  lead_verified: "已核实端口与引线",
  human_uncertain: "人工标记存疑",
  evidence_changed: "证据已变化，请重新判断",
  model_conflict: "模型去向与原生记录不符",
  human_conflict: "相关线段或端口已有人工异议",
  trace_unavailable: "缺少可用的引线证据，请重新分析或核对原图",
  audit_incomplete: "项目尚未完成全局校验",
  audit_conflict: "可能关联接线告警，请先核对相关位置",
  branch_contact_unproven: "分支接点与原生标记不吻合",
  peer_gap: "线端与对端标记中心存在偏移",
  direct_proof_missing: "直连关系缺少独立佐证",
  missing_record: "未找到对应的原生接线记录",
  unverified_line_style: "线型或图层用途不足以证实这是导线",
  competing_edge: "引线与多段线边重合，需核对是否为图框或符号轮廓",
  strip_pointer_unverified: "引线缺少独立记录，端子表未能回指同一接点",
  missing_peer_number: "已看到接点，缺少对端编号",
  multiple_terminals: "同一支路有多个端子，需核对分支",
  foreign_branch: "同网分支涉及其他端口或设备归属不明",
  undeclared_branch: "图上另有分支，原生记录未列出",
  record_wires_disconnected: "同网记录中的导线在图上不连续",
  record_wires_missing: "原生接线记录中的线段未能全部定位",
  route_reference_mismatch: "接线记录指向的针脚不在已核实路径上",
  record_number_mismatch: "端子号与原生记录未能互证",
  conflicting_references: "跨页引用或分支依据有分歧",
  open_references: "本页引线已定位，跨页端子表引用仍需核对",
  conflicting_pairs: "对端编号与配对记录未能互证",
  competing_wire_records: "同一条线对应多条原生记录",
  junction_unproven: "支线与主干交点缺少可见接点",
  lead_uncertain: "引线方向无法区分相邻针脚",
  lead_different: "方向模型与实际落点不一致",
  lead_outside_field: "无法在邻近端口中唯一定位对端",
  lead_unavailable: "端侧方向模型不可用",
  text_uncertain: "相邻号码的文字评分接近",
  text_different: "文字模型与原生编号不一致",
  text_tied: "多个号码评分并列",
  text_unverified: "缺少独立的对端号码核对结果",
  text_missing_target: "未在端口附近找到引用文字",
  text_no_reference: "缺少可靠的编号引用",
  expert_unverified: "模型结果未能与原图证据互证",
}

export const machineLabels = {
  pending: "待复核", conflict: "冲突", negative: "含否定", unknown: "未知", agreed: "一致",
  unanimous_without_records: "直连未见记录", unassigned_number: "其中快照缺本端号",
}
type MachineCategory = "conflict" | "negative" | "unknown" | "agreed"
type MachineSummary = Record<keyof typeof machineLabels | "matched" | "stale", number> & {
  status: "missing" | "invalid" | "unmatched" | "ready"
}
type Votes = Record<"port" | "touch" | "direct", "yes" | "no" | "unknown">
type Answer = Votes & { model: string; reason: string; confidence: number }
type Marker = { insert_handle: string; marker_handle: string; number: string }
type CadEvidence = Votes & {
  reasons: string[]
  near_markers?: Marker[]
  far_markers?: Marker[]
  far_adjacent_lines?: { handle: string; layer: string; at_endpoint: boolean }[]
  far?: number[]
  tolerance?: number
  distance?: number
  marker_distance?: number
  marker_to_wire_distance?: number
  far_marker_distance?: number
}
export type MachinePrelabel = {
  origin: "machine_proposal"
  sample_version: string
  category: MachineCategory
  unanimous_without_records: boolean
  unassigned_number: boolean
  native_records: {
    group: "paired" | "internal_only" | "neither" | "unavailable"
    pairs: { id: string; status: string }[] | null
    internal_links: string[] | null
    port_number: string | null
  }
  suggestion: Votes
  flags: string[]
  cad?: CadEvidence
  responses?: Record<"terra" | "luna", Answer | null>
  direct_note?: string
}

export function machineItemLabel(hint: MachinePrelabel): string {
  if (hint.unanimous_without_records) {
    return hint.unassigned_number ? "直连未见记录 · 快照缺本端号" : "直连未见记录"
  }
  return "预标" + machineLabels[hint.category]
}

export function coverageFilter(query: CoverageQuery, patch: Partial<CoverageQuery>): CoverageQuery {
  const next = { ...query, offset: 0, ...patch }
  if (patch.decisionFilter?.startsWith("ranker_")) {
    next.kind = "port"
    next.statusFilter = ""
  } else if (patch.decisionFilter?.startsWith("candidate_") || patch.decisionFilter?.startsWith("machine_") || patch.decisionFilter === "contact_role") {
    next.kind = "port"
    next.statusFilter = "candidate"
  } else if ((next.decisionFilter.startsWith("candidate_") || next.decisionFilter.startsWith("machine_") || next.decisionFilter === "contact_role") &&
    (next.kind === "wire" || (next.statusFilter && next.statusFilter !== "candidate"))) {
    next.decisionFilter = ""
  } else if (next.decisionFilter.startsWith("ranker_") && next.kind === "wire") {
    next.decisionFilter = ""
  }
  return next
}

export type Decision = {
  action: keyof typeof actionLabels
  contact?: keyof typeof contactLabels | null
  note?: string | null
  alternative_id?: string | null
  created_at?: string
  event_id?: string
}

export const bindingLabels = {
  unresolved: "针脚待核对", pin_only: "已定位针脚", physical_contact: "直连针脚",
  device_internal: "设备内部接线", terminal_attachment: "直连端子", component_net: "多端分支",
}

type PlatePointer = { sheet_id: string; terminal: string; raw_pointer: string; target_marker: string }
export type ContactRole = {
  role: "fixed_contact" | "blade_hinge"
  state: "open"
  opposite_marker: string
  opposite_number: string
  opposite_reason?: string
  opposite_lead?: { peer: { identity: string }; wire_handle: string }
  captions?: { text: string; handle: string }[]
  caption_marker?: string
  direct_reference?: PlatePointer
  opposite_reference?: PlatePointer
  plate_row?: { sheet_id: string; terminals: string[]; insert_handle: string; distinct_references: number }
  reference_conflict?: boolean
  electrical_union_eligible: false
}

export function contactRoleName(role: ContactRole): string {
  return role.role === "fixed_contact" ? "固定触点" : "刀片转轴"
}

export type PinBinding = {
  relation: keyof typeof bindingLabels
  reason?: string
  branch_review?: string
  marker_handle?: string
  local_number?: string
  contact_role?: ContactRole
  label_reference?: "zero" | "absent" | "invalid" | "reciprocal"
  device?: { value: string; label_handle: string; frame_handle?: string; source: "reciprocal_frame" | "shared_label" }
  component?: { identity: string; label_handle: string; pin_text_handle: string; pin_text: string }
  peer?: { insert_handle: string; marker_handle: string; local_number: string; identity?: string; point: number[] }
  peer_cross_checks?: { kind: "peer_mapping" | "strip_reference"; sheet_id: string; other: string }[]
  native_route?: {
    status: "review" | "verified"
    source_handle?: string
    reference?: "local" | "peer"
    wire_handles?: string[]
  }
  net?: {
    wire_handles: string[]
    paths: Record<string, { line_id: string; junction_handle?: string }[]>
    comparison: {
      status: "confirmed" | "review" | "conflict"
      view_sheet_id: string; view_target: string; row_sheet_id: string; row_target: string
      row_mismatch?: { expected: string; actual: string } | null
    }
  }
}

type Destination = {
  port_id?: string
  insert_handle: string
  local_number: string
  identity?: string | null
  point: number[]
}

export type CoverageItem = {
  review_priority?: "conflict" | "destination" | "unknown"
  item_id: string
  kind: "port" | "wire"
  file_id: string
  sheet_id: string
  coverage_status: string
  coordinates: number[][]
  handle?: string
  layer?: string
  definition?: string
  insert_handle?: string
  marker_handle?: string
  endpoint_aliases?: string[]
  wire_contacts?: { wire_handle?: string }[]
  port_ids?: string[]
  reason_codes?: string[]
  sources?: string[]
  relations?: { id: string; class: string; kind?: string; peer?: string }[]
  recognition?: { kind: string; peer?: string; status: "corroborated" | "other_partner" | "uncorroborated" }
  native_evidence?: {
    marker_observed: boolean
    port_number: string | null
    terminal_handle: string | null
    pairs: { id: string; status: string }[]
    internal_links: string[]
    wire_handle: string | null
  } | null
  evidence?: unknown[] | { peer_observations?: { instance_path: string }[] }
  decision: Decision | null
  machine_prelabel?: MachinePrelabel | null
  pin_binding?: PinBinding
  label_ranking?: LabelRanking
  lead_trace?: {
    status: "verified" | "offset" | "review"
    comparison?: "agree" | "geometry" | "conflict"
    geometry?: { status: string; direct_pin?: Destination; terminals: Destination[]; wire_handles: string[] }
    cad?: { terminals: Destination[]; wire_handles: string[]; end_count?: number }
    proof?: "geometry_and_record"
    path?: { handle: string; junction?: string }[]
    peer?: PinBinding["peer"]
    device?: PinBinding["device"]
    source_handle?: string
    witness_handle?: string
    witness_sheet?: string
    strip_pointer?: { name: string; sheet_id: string; row: string }
    open_references?: Array<{ sheet_id: string; name?: string; row?: string; reason: string }>
    gap?: {
      endpoint: number[]; marker: number[]; distance: number; registered: string; wire_handle: string
      same_offset?: { wire_handle: string; dx: number; dy: number }
    }
  }
  candidate_decision?: {
    version?: string
    status: "review" | "automatic"
    queue?: "pending" | "diagnostic" | "attached" | "excluded"
    explanation?: string
    category?: string
    reason: string
    scope?: "internal_lead" | "component_pin" | "physical_lead"
    issue_ids?: string[]
    conflicting_items?: (Decision & { item_id: string; handle?: string; kind: "port" | "wire" })[]
    lead?: { status: string; size?: number; version?: string; suggestion?: string }
    text?: string
  }
}

export type CoverageSheet = {
  file_id: string
  sheet_id: string
  filename: string
  sheet_title?: string
  sheet_no?: string
}

type CoverageMetric = {
  observations: number
  project_relations: number
  eligible_observed: number
  status_counts: Record<string, number>
}

type ResponseRun = { project_id: string; run_id: string }

export type CoveragePage = ResponseRun & {
  available: boolean
  candidate_summary?: {
    total: number; pending: number; automatic: number; human: number
    path: number; internal: number; problems?: number
    attached: number; diagnostic: number; excluded: number
    by_issue: Record<string, number>
    diagnostics: Record<string, number>
    network?: { intervened: number; solved: number; manual: number }
    reasons: Record<string, number>
  }
  machine_summary?: MachineSummary
  summary?: { ports?: CoverageMetric; wires?: CoverageMetric; neural_ranker?: RankingSummary; pin_bindings?: {
    physical_pins: number; named_component_pins: number; named_peers: number; contact_roles?: number
  } }
  problem_count?: number | null
  group_sizes?: number[] | null
  items: CoverageItem[]
  sheets: CoverageSheet[]
  total: number
  reviewed_count: number
}

export type Alternative = Pick<CoverageItem, "item_id" | "kind" | "coordinates"> & { label: string }
export type CoverageDetail = ResponseRun & {
  item: CoverageItem
  alternatives: Alternative[]
  history: Decision[]
  hints: (Decision & { sheet_id: string; message: string; conflict: boolean; instance_path: string })[]
  outcome: null | { knowledge: boolean; sample: boolean; ranking: boolean; reason: string }
}

export function checkCoverageTarget<T extends ResponseRun & { item?: CoverageItem }>(run: CoverageRun, result: T, id?: string): T {
  if (result.project_id !== run.projectId || result.run_id !== run.runId || (id && result.item?.item_id !== id)) {
    throw new Error("覆盖记录与当前图纸或校验批次不一致，请重新打开。")
  }
  return result
}

export const contactVersion = "physical-contact-v3"

function destinationText(p: Destination) {
  const location = `图块 ${p.insert_handle} · 针脚 ${p.local_number}`
  return p.identity ? `${p.identity}（${location}）` : `${location}（${coordinateText([p.point])}）`
}

export function leadGuidance(item: CoverageItem) {
  const trace = item.lead_trace
  const drawn = trace?.geometry?.terminals ?? []
  const declared = trace?.cad?.terminals ?? []
  const rows = (label: string, ports: Destination[]) => ({ label, text: ports.map(destinationText).join("、") })
  if (trace?.comparison === "conflict") {
    return [rows("图面走线", drawn), rows("原生记录", declared)]
  }
  if (drawn.length) return [rows(trace?.comparison === "agree" ? "图面与原生记录一致" : "仅图面走线", drawn)]
  if (trace?.geometry?.direct_pin) return [rows("仅图面走线", [trace.geometry.direct_pin])]
  if (declared.length) return [rows("原生记录", declared)]
  const decision = item.candidate_decision
  const suggestion = decision?.lead?.suggestion
  if (decision?.status === "review" && decision.version === contactVersion && suggestion
      && trace?.geometry?.status === "complete"
      && trace.geometry.wire_handles.length === 1 && (trace.cad?.wire_handles.length ?? 0) <= 1) {
    return [{ label: "模型建议，未经记录验证", text: suggestion }]
  }
  return []
}

export function reviewQuestion(item: CoverageItem) {
  const trace = item.lead_trace
  if (item.candidate_decision?.explanation) return item.candidate_decision.explanation
  const reason = item.candidate_decision?.reason
  if (reason === "human_conflict" || reason === "audit_conflict" || reason === "open_references") return
  if (trace?.comparison === "conflict") return "去向冲突，请核对图面走线与原生记录。"
  if (trace?.geometry?.status === "limit") return "遍历已达上限，未采用部分结果。请核对完整走线。"
  if (trace?.geometry?.direct_pin) return "这个位置的对端编号是什么？"
  if (trace?.comparison !== "agree") return
  if (reason === "own_marker_unproven" || reason === "source_contact_unproven") return "本端是哪个针脚？"
  if (reason === "missing_peer_number") return "这个位置的对端编号是什么？"
  if (reason === "foreign_branch" || reason === "record_number_mismatch") {
    if ((trace.geometry?.terminals.length ?? 0) > 1) return "图面通向多个端子，请核对各分支。"
    if (!trace.geometry?.terminals[0]?.identity) return "请核对对端编号。"
    if ((trace.cad?.end_count ?? 0) > 1) return "原生记录另有端点或编号，请核对完整记录。"
  }
}

export function itemName(item: CoverageItem): string {
  if (item.kind === "wire") return `线段 ${item.handle || item.item_id}`
  const pin = item.pin_binding
  if (pin?.local_number) {
    const local = pin.component?.identity || (pin.contact_role ? contactRoleName(pin.contact_role) : `本地针脚 ${pin.local_number}`)
    const peer = item.lead_trace?.comparison ? undefined
      : item.lead_trace?.peer?.identity || pin.peer?.identity || (pin.peer && `图块 ${pin.peer.insert_handle} 针脚 ${pin.peer.local_number}`)
    return [peer ? local + " → " + peer : local, item.insert_handle && "图块 " + item.insert_handle].filter(Boolean).join(" · ")
  }
  const native = item.native_evidence
  const number = native?.port_number || item.endpoint_aliases?.join(" / ")
  const label = number ? "端口 " + number : item.definition || "无编号端口"
  const marker = native?.terminal_handle || (!item.marker_handle?.startsWith("discovered:") && item.marker_handle)
  return [label, item.insert_handle && "图块 " + item.insert_handle, marker && "标记 " + marker].filter(Boolean).join(" · ")
}

export function recognitionNotes(item: CoverageItem): string[] {
  const notes: string[] = []
  const found = (kind: string) => item.relations?.some(r => r.kind === kind)
  const rec = item.recognition
  if (rec?.peer) {
    if (rec.status === "corroborated" && found("native_block_pin")) notes.push(`对端 ${rec.peer}，已由其他图页印证`)
    if (rec.status === "uncorroborated") notes.push(`图上读出对端 ${rec.peer}，尚无其他图页印证`)
    if (rec.status === "other_partner") notes.push(`图上读出对端 ${rec.peer}，其他图页记录不同`)
  }
  for (const [kind, proof] of [["paired_on_sheet", "本图已有通过的配对"], ["confirmed_elsewhere", "已由其他图页印证"], ["drawn_pair", "图上连线与已有配对一致"]]) {
    const peer = item.relations?.find(r => r.kind === kind)?.peer
    if (peer) notes.push(`对端 ${peer}，${proof}`)
  }
  // XDI: links are the earlier SuperWORKS records; not all of them leave the coverage denominator.
  if (item.relations?.some(r => r.kind === "device_internal" && !r.id.startsWith("XDI:"))) {
    notes.push("同一装置内部连接，不计入覆盖率")
  }
  if (found("unnamed_equipment")) notes.push("连接的元件没有编号，不审计")
  if (found("no_external_connection")) notes.push("未接外部线路")
  return notes
}

export function coordinateText(points: number[][]): string {
  return points.map(point => point.map(v => Number(v.toFixed(3))).join(", ")).join(" → ")
}

export function decisionPayload(decision: Decision) {
  const { action, contact, alternative_id, note } = decision
  if (action === "undo") return { action }
  const canJudgeContact = action === "correct" || action === "confirm"
  return {
    action,
    note: note?.trim() || null,
    alternativeId: action === "correct" ? alternative_id || null : null,
    contact: canJudgeContact ? contact || null : null,
  }
}
