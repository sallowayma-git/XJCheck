import { useEffect, useEffectEvent, useRef, useState } from "react"
import { desktopApi } from "../lib/desktopApi"
import { resolveSheetName } from "../lib/issueLocations"
import {
  actionLabels, contactLabels, coordinateText, coverageLabels, initialCoverageQuery, itemName, reasonLabels,
  bindingLabels, contactRoleName, coverageFilter, machineItemLabel, machineLabels,
  candidateViews, defaultReviewQuery, reviewReasons,
  type CoveragePage, type CoverageRun, type CoverageQuery, type CoverageDetail, type CoverageItem,
  type CoverageSheet, type Decision, type Alternative, type ContactRole,
} from "../lib/coverage"
import { LocationPreviewPane, type LocationPreviewPaneProps } from "./LocationPreviewPane"
import { rankingSubject, referenceGapLabels } from "../lib/terminalRanker"
import { MachineProposal } from "./MachineProposal"
import "./CoverageReview.css"

type Props = CoverageRun & Pick<LocationPreviewPaneProps, "clientSessionId" | "clientSessionEpoch" | "previewMode"> & {
  onSummary: (summary: NonNullable<CoveragePage["candidate_summary"]>) => void
  onClose: () => void
}

function sheetName(sheet: CoverageSheet | undefined, fallback: string) {
  if (!sheet) return fallback
  const { name, page, source } = resolveSheetName({ sheetTitle: sheet.sheet_title, sheetNo: sheet.sheet_no, filename: sheet.filename })
  return [page && source !== "page" ? page : null, name, sheet.sheet_id].filter(Boolean).join(" · ")
}

function decisionText(value: Decision) {
  return [actionLabels[value.action], value.contact && contactLabels[value.contact], value.alternative_id, value.note].filter(Boolean).join(" · ")
}

function CoverageSummary({ page, blocked, select }: { page: CoveragePage; blocked: boolean; select: (v: string) => void }) {
  const pins = page.summary?.pin_bindings
  const rank = page.summary?.neural_ranker
  return (
    <div className="cov-summary">
      {(["ports", "wires"] as const).map(kind => {
        const metric = page.summary?.[kind]
        if (!metric) return null
        const pct = metric.eligible_observed ? (100 * metric.project_relations / metric.eligible_observed).toFixed(1) + "%" : "—"
        return <span key={kind}>{kind === "ports" ? "端口" : "线段"} {metric.observations} · 项目关系 <strong>{metric.project_relations} / {metric.eligible_observed}（{pct}）</strong></span>
      })}
      {pins && <span>候选中已定位针脚 <strong>{pins.physical_pins}</strong> · 已知本端工程号 {pins.named_component_pins} · 已知直连对端号 {pins.named_peers}</span>}
      {!!pins?.contact_roles && <button className="ghost-button" disabled={blocked} onClick={() => select("contact_role")}>
        查看开关触点 {pins.contact_roles}
      </button>}
      {rank && <div className="cov-rank-overview">
        {rank.status === "unavailable" ? <span>端侧神经网络本次未能运行，接线校验不受影响</span> : <>
          <details className="cov-rank-info">
            <summary><strong>端侧神经网络</strong>　文字排序 {rank.ranked} 组 · 与原生引用一致 {rank.agreed} 组</summary>
            <div>文字模型 {rank.version} · 本机 CPU · {rank.features} 项输入 → 隐藏层 {rank.hidden} 个单元 → 1 个排序分数 · {rank.elapsed_ms} ms</div>
            <div>文字模型用 CAD 双向引用训练，按文字位置、引线方向和字符形态排序，不补写工程号。</div>
            {rank.lead_checks?.lead_version && <div>方向模型 {rank.lead_checks.lead_version} 用原生接线记录训练。它根据引线方向和周边针脚布局选择接点，再与图上实际落点核对。</div>}
            {rank.physical_anchors != null && <>
              <div>原生端口 {rank.terminal_ports} 个，其中 {rank.physical_anchors} 个与引线精确对应，{rank.no_reference} 个精确接点缺可用文字引用。</div>
              <div>模型同时比较文字对齐点、图块位置和相邻针脚布局。已排序组中，{rank.dense} 组有至少 3 个候选，{rank.multi_lead} 组有多条引线。</div>
            </>}
            {!!rank.display_instances && <div>{rank.display_instances} 个图块有独立标注但缺少针号，其中 {rank.anchored_displays} 个图块有引线精确对应的针脚。</div>}
            {!!rank.unranked_symbol_items && <div>有 {rank.unranked_symbol_items} 项仅展示图块文字，引线尚未核实，未参与排序。</div>}
            {!!rank.multi_view && <div>有 {rank.multi_view} 组参考了同一端子的其他接点，其中 {rank.view_changed} 组综合评分后首选有变化。</div>}
            <div>按针脚核对 {rank.anchors} 组，单候选 {rank.single} 组，未定位 {rank.missing_target} 组
              {!!rank.missing_symbols && `（涉及 ${rank.missing_symbols} 个图块）`}，候选过多 {rank.crowded} 组，并列 {rank.tied} 组
              {!!rank.ambiguous && `，重复文字句柄 ${rank.ambiguous} 组`}。</div>
            <div>同一标注可能由多个针脚引用。筛选按钮按复核项计数，排序按针脚计数。与原生引用一致不代表接线正确。</div>
          </details>
          {!!rank.multi_lead_items &&
            <button className="ghost-button" disabled={blocked} onClick={() => select("ranker_multi_lead")}>
              多引线 {rank.multi_lead_items} 项
            </button>}
          {!!rank.local_items &&
            <button className="ghost-button" disabled={blocked} onClick={() => select("ranker_local_pin")}>
              仅有局部号 {rank.local_items} 项
            </button>}
          {!!rank.symbol_items &&
            <button className="ghost-button" disabled={blocked} onClick={() => select("ranker_symbol_display")}>
              仅有图块标注 {rank.symbol_items} 项
            </button>}
          {!!rank.view_changed_items &&
            <button className="ghost-button" disabled={blocked} onClick={() => select("ranker_view_changed")}>
              综合评分后首选变化 {rank.view_changed_items} 项
            </button>}
          {!!rank.no_reference_items &&
            <button className="ghost-button" disabled={blocked} onClick={() => select("ranker_no_reference")}>
              缺可用引用 {rank.no_reference_items} 项
            </button>}
          {!!rank.tied_items &&
            <button className="ghost-button" disabled={blocked} onClick={() => select("ranker_tied")}>
              候选并列 {rank.tied_items} 项
            </button>}
          {(rank.review_items ?? rank.different + (rank.missing_target ?? 0)) > 0 &&
            <button className="ghost-button" disabled={blocked} onClick={() => select("ranker_difference")}>
              查看分歧和未定位 {rank.review_items ?? rank.different + (rank.missing_target ?? 0)}
            </button>}
          {rank.lead_checks?.lead_version && <span>方向核对 · {rank.lead_checks.lead_version}</span>}
        </>}
      </div>}
      <span className="muted">分母为审核范围内有接触或导线证据的对象。候选单列，覆盖率不代表召回率。</span>
    </div>
  )
}

const pinReasons: Record<string, string> = {
  own_marker_unproven: "未找到唯一且精确重合的本端针脚",
  no_unique_drawn_lead: "尚无唯一的引线",
  wire_missing_or_ambiguous: "未能核实唯一的可见直线",
  source_contact_unproven: "线端与本端针脚未能精确对应",
  competing_peer_markers: "对端有多个重叠标记",
  no_direct_peer_marker: "直线末端未见针脚，可能存在续线",
  peer_contact_unproven: "直线末端与对端针脚未能精确对应",
  other_record_unverified: "另一侧的原生接线记录未能核实",
  other_device_unverified: "另一侧的设备或端子号未能核实",
  same_terminal_instance: "另一侧指向同一个端子实例",
}

const reasonName = (code?: string) => code && (reviewReasons[code] || pinReasons[code]) || "需要核对原图"

type OpenRelated = (kind: string, itemId: string) => void

function CandidateCheck({ item, openRelated, locked }: { item: CoverageItem; openRelated: OpenRelated; locked: boolean }) {
  if (item.coverage_status !== "candidate") return null
  const result = item.candidate_decision
  const trace = item.lead_trace
  const automatic = result?.status === "automatic" && !item.decision
  return <div className={automatic ? "cov-rank-hint" : "cov-clue"}>
    <strong>{result?.reason === "human_conflict" ? "相关人工意见需要核对" : item.decision ? "已记录人工意见" : automatic ? "自动核实 · 无需操作" : "请核对"}</strong>
    <div>{item.decision ? decisionText(item.decision) : reasonName(result?.reason ?? "trace_unavailable")}</div>
    {result?.conflicting_items?.map(other => <div key={other.item_id}>
      <button className="ghost-button" disabled={locked} onClick={() => openRelated(other.kind, other.item_id)}>
        查看{other.kind === "wire" ? "线段" : "端口"} {other.handle} · {decisionText(other)}
      </button>
    </div>)}
    {result?.issue_ids?.length ? <div>关联问题 {result.issue_ids.join("、")}</div> : null}
    {trace?.open_references?.map((ref, i) => <div key={i}>
      {ref.sheet_id} · 端子表 {ref.name}（行 {ref.row}）{ref.reason === "source_reference_unverified"
        ? "的表头或引用来源未核实。" : "的引用与当前接点未能完整互证。"}
    </div>)}
    {trace?.gap && <div>导线 {trace.gap.wire_handle} 的线端与原生记录所指的 {trace.gap.registered} 相距 {trace.gap.distance} 个绘图单位。请查看是否存在间隙。</div>}
    {trace?.gap?.same_offset && <div>同一符号的另一接点相对导线 {trace.gap.same_offset.wire_handle} 也偏移了相同距离和方向（X {trace.gap.same_offset.dx}，Y {trace.gap.same_offset.dy}）。请核对符号位置，程序未自动接通。</div>}
    {trace?.status === "verified" && <>
      <div>{trace.device?.value && `设备 ${trace.device.value} · `}{item.pin_binding?.component?.identity || `本地针脚 ${item.pin_binding?.local_number}`} → <strong>{trace.peer?.identity}</strong></div>
      <div>引线 {trace.path?.map(step => step.handle).join(" → ")}{trace.source_handle && ` · 原生记录 ${trace.source_handle}`}</div>
      {trace.witness_handle && <div>此线没有独立接线记录。图面两端均落在针脚上，另有导线 {trace.witness_handle} 的原生记录和 {trace.witness_sheet} 的跨页引用指向同一接点。</div>}
      {trace.strip_pointer && <div>{trace.strip_pointer.sheet_id} 端子表 {trace.strip_pointer.name}（行 {trace.strip_pointer.row}）也回指这个针脚。</div>}
      {trace.path?.some(step => step.junction) && <div>经过图上接点 {trace.path.filter(s => s.junction).map(s => s.junction).join("、")}</div>}
      {result?.lead?.status === "agrees" && <div>方向模型在 {result.lead.size} 个候选中选中了实际接点。</div>}
      {result?.lead?.status === "single" && <div>引线方向只有一个候选接点，无需模型排序。</div>}
      {result?.text === "agrees" && <div>文字模型首选与端子引用一致。</div>}
      {result?.text === "single" && <div>附近仅有一处匹配的引用文字。</div>}
      <small>{result?.scope === "internal_lead" ? "仅核实此实例的引线去向，局部针号不作工程号。" : "核实范围为图上的端口和引线。"}接线问题仍单独校验。</small>
    </>}
  </div>
}

function ContactEvidence({ role }: { role: ContactRole }) {
  const row = role.plate_row
  return <div className="cov-switch">
    <strong>{contactRoleName(role)} · 图示断开</strong>　两侧引线分开核对，不推定导通。
    {!!role.captions?.length && <div>同行文字（{role.caption_marker === role.opposite_marker ? "另一侧" : "本侧"}引线上方）　{role.captions.map(h => h.text).join(" / ")}</div>}
    <div>另一侧针脚 {role.opposite_number} · {role.opposite_lead
      ? `引线 ${role.opposite_lead.wire_handle} 接到 ${role.opposite_lead.peer.identity}`
      : (pinReasons[role.opposite_reason || ""] ?? "引线待核对")}</div>
    {role.reference_conflict && <div className="diagnostic-error">跨页指针重复或归属不一致，尚未采用背板对应关系。</div>}
    {role.direct_reference && <div title={role.direct_reference.raw_pointer}>
      背板 {role.direct_reference.sheet_id} 的 {role.direct_reference.terminal} 直接引用本端针脚
    </div>}
    {role.opposite_reference && <div title={role.opposite_reference.raw_pointer}>
      背板 {role.opposite_reference.sheet_id} 的 {role.opposite_reference.terminal} 引用另一侧针脚
    </div>}
    {row && <div>背板 {row.sheet_id} · {row.terminals.join("、")} 位于同一行，仅核对排布。</div>}
  </div>
}

function RankingHint({ item }: { item: CoverageItem }) {
  const result = item.label_ranking
  if (!result) return null
  if (result.status === "no_reference") return <section className="cov-rank-hint">
    <strong>{rankingSubject(result)} · {referenceGapLabels[result.reason]}</strong>
    <div>已定位针脚和引线。{result.reason === "shared_label"
      ? "共用标注可能只是设备前缀，无法单独确定这个针脚的编号。"
      : "缺少可用于核对的独立文字引用，请结合图块和接线位置查看原图。"}</div>
    <small>未参与文字排序，保留原有接线记录。</small>
  </section>
  const slots = result.pin_slots === "absent" ? "图块没有针号字段" : result.pin_slots === "zero" ? "针号字段均为空" : "未单独标注针号"
  if (result.status === "symbol_reference") return <section className="cov-rank-hint">
    <strong>CAD 图块标注 · 引线未核实</strong>
    <div>文字 <b>{result.native}</b>（{result.native_handle}）与这个图块单独互引。{slots}。</div>
    <small>目前只能确认文字归属。引线与针脚的对应关系未通过核对，未参与神经网络排序。</small>
  </section>
  return <section className="cov-rank-hint">
    <strong>{result.status === "single_reference" ? "CAD 双向引用" : "端侧神经网络"} · {rankingSubject(result)}</strong>
    {!!result.lead_count && <div>同一针脚有 {result.lead_count} 条引线，合并核对一次文字。导线连接关系另行校验。</div>}
    {result.local_pin && <div>仅核对{result.subject === "peer" ? "对端" : "本图块"}的局部针号，设备标签缺失，无法确定完整工程号。</div>}
    {result.shared_display && <div>本针脚未单独标号，核对的是同一图块共用的标注。</div>}
    {result.symbol_display && <div>文字仅与{result.subject === "peer" ? "直连对端的" : "当前"}图块互引。{slots}，不能据此确定针脚的工程号。</div>}
    {result.status === "missing_target"
      ? <div>{result.distance != null
        ? `引用文字 ${result.native}（${result.native_handle}）距针脚约 ${result.distance} 个图纸单位，超出搜索范围。`
        : "附近未找到唯一的原生引用文字。"}本组未排序，请核对标注位置。</div>
      : result.status === "tied"
      ? <>
        <div>首位候选并列　{result.candidates.map(c => c.value + "（" + c.handle + "）").join("、")}</div>
        <div>原生引用 {result.native}（{result.native_handle}）。模型无法区分这些候选，未选定编号。</div>
      </>
      : result.status === "single_reference"
      ? <div>{result.symbol_display ? "图块文字" : result.local_pin ? "局部号" : "端子号"} <b>{result.native}</b>（{result.native_handle}）只有一个候选，未参与排序。</div>
      : <>
        <div>{result.size} 个候选 · 首选 <b>{result.top}</b>（{result.top_handle}）</div>
        {!!result.view_count && <div>同一端子的 {result.view_count} 个接点均能看到这组候选，按各接点评分的平均值排序。</div>}
        {!!result.other_markers?.length && <div>共同参与核对的其他针脚标记　{result.other_markers.join("、")}</div>}
        {result.individual_tied && <div>仅看这个接点时，首位有多个候选并列。</div>}
        {result.individual_top && <div>仅看这个接点时首选为 {result.individual_top}（{result.individual_top_handle}）。</div>}
        <div>原生引用 {result.native}（{result.native_handle}）· {result.agrees ? "首选一致" : `分歧，原生标注排第 ${result.native_rank}`}</div>
        {result.opposite_owner && <div>首选文字由同一根线的另一端 {result.opposite_owner} 引用，已保留本端原生记录。</div>}
      </>}
    <small>{result.status === "ranked" && result.model + " · 本机运行，"}核对文字归属，保留原图接线和编号。</small>
  </section>
}

function PinEvidence({ item }: { item: CoverageItem }) {
  const pin = item.pin_binding
  if (!pin) return null
  const { device, component, peer, net, native_route: route } = pin
  const match = net?.comparison
  return <div className="cov-clue">
    <strong>{bindingLabels[pin.relation]}</strong>
    {pin.local_number && <> · 图块针脚 {pin.local_number} · 标记 {pin.marker_handle}</>}
    {pin.label_reference === "zero" && <> · 设备标签引用为 0</>}
    {pin.label_reference === "invalid" && <> · 设备标签引用未通过核对</>}
    {pin.contact_role && <ContactEvidence role={pin.contact_role} />}
    {device && <div>所属设备 <strong>{device.value}</strong>　{device.frame_handle
      ? `设备框 ${device.frame_handle} 与标签 ${device.label_handle} 双向引用`
      : `两端共同引用标签 ${device.label_handle}`}</div>}
    {component ? <div>本端工程号 <strong>{component.identity}</strong>　标签 {component.label_handle} · 触点文字 {component.pin_text_handle}</div>
      : pin.local_number && <div>{item.candidate_decision?.status === "automatic"
        ? "本端使用图块实例和本地针号定位，不生成新的工程号。"
        : "本端工程号待确认。图块针脚序号仅用于定位。"}</div>}
    {peer && <div>直连对端 <strong>{peer.identity || "工程号待确认"}</strong>　图块 {peer.insert_handle} · 针脚 {peer.local_number} · 标记 {peer.marker_handle}</div>}
    {route && <div>{route.status === "verified"
      ? `原生接线记录 ${route.source_handle} 指向${route.reference === "local" ? "本端" : "对端"}针脚，导线和对端标记吻合。`
      : "原生接线记录未能与图面完整核对，请复查引线与端口。"}</div>}
    {((net?.wire_handles?.length || 0) > 1 || (route?.status === "verified" && (route.wire_handles?.length || 0) > 1))
      && <div>青色实线为当前引线，棕色虚线为同网支路。</div>}
    {net && match && <>
      <div>同网端子 {Object.keys(net.paths).join("、")} · 跨页{({ confirmed: "一致", review: "待核对", conflict: "冲突" })[match.status]}</div>
      <div>背板 {match.row_sheet_id} 标至 {match.row_target} · 元件图 {match.view_sheet_id} 标至 {match.view_target}</div>
      {match.row_mismatch && <div>背板分支标为 {match.row_mismatch.actual}，同网记录为 {match.row_mismatch.expected}</div>}
    </>}
    {pin.branch_review && <div>分支记录与图面未能完整互证，请核对编号和实际接点。</div>}
    {pin.peer_cross_checks?.map((row, i) => <div key={i}>
      {row.kind === "strip_reference" ? "端子排引用" : "对端另一个接点"} · {row.sheet_id} 记录 {row.other} 与 {peer?.identity} 的接线
    </div>)}
    {pin.reason && item.lead_trace?.status !== "verified" && <div>{pinReasons[pin.reason] || "接线依据不足"}</div>}
  </div>
}

function Evidence({ item }: { item: CoverageItem }) {
  const native = item.native_evidence
  const peers = !Array.isArray(item.evidence) && item.evidence?.peer_observations
  const contacts = [...new Set(item.wire_contacts?.map(c => c.wire_handle).filter(Boolean) ?? item.port_ids)]
  const reasons = [...new Set(item.reason_codes?.map(code => reasonLabels[code] || code))]
  return (
    <section className="cov-evidence">
      <strong>{coverageLabels[item.coverage_status] ?? item.coverage_status} · {itemName(item)}</strong>
      <div>{item.file_id} / {item.sheet_id}　{coordinateText(item.coordinates)}</div>
      <PinEvidence item={item} />
      {native && <div>
        原始快照 · {native.marker_observed ? "已找到图块触点" : "未找到独立触点标记"} · 原有配对 {native.pairs.length} 条
        {native.pairs.some(p => p.status === "review") && "（原有配对需核对，独立于端口判断）"} · 内部连接 {native.internal_links.length} 条
      </div>}
      {contacts?.length ? <div>{item.kind === "port" ? "接触线段" : "关联端口"}　{contacts.join("、")}</div> : null}
      {item.relations?.length ? <div>关系　{item.relations.map(r => r.id + " · " + (r.class === "discarded" ? "配对未采用" : coverageLabels[r.class] || r.class)).join("、")}</div> : null}
      {reasons.length > 0 && <div>{reasons.join("。")}。</div>}
      {peers && peers.length > 0 && <div>参考图块　{peers.map(p => p.instance_path).join("、")}</div>}
      <details><summary>查看原始依据</summary><pre>{JSON.stringify(item, null, 2)}</pre></details>
    </section>
  )
}

function Learning({ detail }: { detail: CoverageDetail }) {
  const { hints, outcome, history } = detail
  return (
    <section className="cov-learning">
      <strong>项目知识与训练样本</strong>
      {outcome ? (
        <div>知识 {outcome.knowledge ? "已记录" : "未收录"} · 训练样本 {outcome.sample ? "已收录" : "未收录"} · 排序样本 {outcome.ranking ? "已收录" : "未收录"}
          <div className="muted">{outcome.reason}</div>
        </div>
      ) : <div className="muted">暂无收录记录</div>}
      {hints?.length ? <details open>
        <summary>相似标注 {hints.length} 条 · 仅供参考</summary>
        {hints.map(hint => <div key={hint.event_id} className={hint.conflict ? "diagnostic-error" : ""}>
          {hint.sheet_id} · {hint.instance_path} · {decisionText(hint)}　{hint.message}
        </div>)}
      </details> : null}
      {history?.length ? <details><summary>标注历史 {history.length} 条</summary>
        {history.map(h => <div key={h.event_id}>{h.created_at} · {decisionText(h)}</div>)}
      </details> : null}
    </section>
  )
}

function ReviewItem({ context, item, title, onSaved, lock, openRelated }: {
  context: Props
  openRelated: OpenRelated
  item: CoverageItem
  title: string
  onSaved: (result: CoverageDetail) => void
  lock: (value: boolean) => void
}) {
  const { projectId, runId, clientSessionId, clientSessionEpoch, previewMode } = context
  const [detail, setDetail] = useState<CoverageDetail>()
  const [draft, setDraft] = useState<Decision | null>(item.decision)
  const [alternativeSearch, setAlternativeSearch] = useState("")
  const [alternatives, setAlternatives] = useState<Alternative[]>([])
  const [previewId, setPreviewId] = useState(item.item_id)
  const [busy, setBusy] = useState(false)
  const [editing, setEditing] = useState(false)
  const [error, setError] = useState("")
  const [retry, setRetry] = useState(0)
  const run = { projectId, runId }
  const correcting = draft?.action === "correct"
  const canSave = draft && (!correcting || draft.alternative_id || draft.note?.trim())
  const port = item.kind === "port"
  const actions = { confirm: port ? "是端口" : "是导线", reject: port ? "不是端口" : "不是导线", duplicate: "已识别重复", correct: "纠正接线", uncertain: "存疑" } as const
  const dirty = draft !== item.decision
  const automatic = !item.decision && item.candidate_decision?.status === "automatic"

  useEffect(() => {
    let stale = false
    const timer = window.setTimeout(() => {
      desktopApi.loadCoverageDetail({ projectId, runId }, item.item_id).then(payload => {
        if (!stale) {
          setDetail(payload)
          setAlternatives(payload.alternatives)
        }
      }).catch(e => { if (!stale) setError(String(e)) })
    }, 100)
    return () => { stale = true; window.clearTimeout(timer) }
  }, [projectId, runId, item.item_id, retry])

  function update(next: Decision | null) {
    setDraft(next)
    setError("")
    lock(next !== item.decision)
  }

  async function searchAlternatives() {
    setBusy(true)
    lock(true)
    setError("")
    try {
      const next = await desktopApi.loadCoverageDetail(run, item.item_id, alternativeSearch.trim())
      setAlternatives(next.alternatives)
    } catch (e) {
      setError(String(e))
    } finally {
      setBusy(false)
      lock(dirty)
    }
  }

  async function save(decision: Decision) {
    setBusy(true)
    lock(true)
    setError("")
    try {
      const next = await desktopApi.setCoverageDecision(run, item.item_id, decision)
      lock(false)
      onSaved(next)
    } catch (e) {
      setBusy(false)
      lock(dirty)
      setError(String(e))
    }
  }

  return (
    <div className="cov-inspector">
      <div className="cov-drawing">
        <LocationPreviewPane
          key={previewId}
          caption={title} subcaption={previewId === item.item_id ? "当前对象 · 红圈为端口，青线为导线" : "备选对象"}
          projectId={projectId} runId={runId} sheetId={item.sheet_id}
          issueId={"coverage:" + previewId} lineGroupId={null} focus={null} highlightBox={null}
          clientSessionId={clientSessionId} clientSessionEpoch={clientSessionEpoch}
          previewMode={previewMode} emptyText="当前对象没有可用的预览。"
        />
        {previewId !== item.item_id && <button className="ghost-button" onClick={() => setPreviewId(item.item_id)}>返回当前对象</button>}
        <Evidence item={detail?.item ?? item} />
      </div>
      <div className="cov-editor">
        {error && <p role="alert" className="diagnostic-error">{error}
          {!detail && <button className="ghost-button" onClick={() => { setError(""); setRetry(retry + 1) }}>重试</button>}
        </p>}
        {!detail ? !error && "正在读取标注…" : <>
          <CandidateCheck item={detail.item} openRelated={openRelated} locked={busy || dirty} />
          {detail.item.candidate_decision ? <details className="cov-model-details">
            <summary>查看模型和预标依据</summary>
            <RankingHint item={detail.item} />
            {detail.item.machine_prelabel && <MachineProposal hint={detail.item.machine_prelabel} />}
          </details> : <>
            <RankingHint item={detail.item} />
            {detail.item.machine_prelabel && <MachineProposal hint={detail.item.machine_prelabel} />}
          </>}
          {automatic && <button className="ghost-button" disabled={dirty || busy}
            aria-expanded={editing} onClick={() => setEditing(value => !value)}>
            {editing ? "收起纠正表单" : "纠正自动核实结果"}
          </button>}
          {(!automatic || editing) && <fieldset disabled={busy}>
            <legend>人工标注 · {item.decision ? decisionText(item.decision) : item.candidate_decision?.status === "automatic" ? "可选纠正" : "待判断"}</legend>
            <span className="muted">
              {port ? "先核对红圈处是否为端口。" : "先核对青色线段是否为导线。"}
              确认后可单独判断接线。若图中已记录同一对象，选“已识别重复”。
            </span>
            <div className="cov-actions">
              {Object.entries(actions).map(([key, label]) => (
                <button key={key} className="ghost-button" aria-pressed={draft?.action === key} onClick={() => {
                  if (draft?.action !== key) {
                    setPreviewId(item.item_id)
                    update({ action: key as Decision["action"], note: draft?.note })
                  }
                }}>{label}</button>
              ))}
            </div>
            {correcting && <>
              <label>同页备选{port ? "线段" : "端口"}
                <span className="cov-row">
                  <input value={alternativeSearch} placeholder="句柄 / 编号 / ID" onChange={e => setAlternativeSearch(e.target.value)}
                    onKeyDown={e => { if (e.key === "Enter" && !e.nativeEvent.isComposing) void searchAlternatives() }} />
                  <button className="ghost-button" onClick={searchAlternatives}>查找</button>
                </span>
              </label>
              <select aria-label="选择纠正对象" value={draft?.alternative_id ?? ""} onChange={e => {
                setPreviewId(e.target.value || item.item_id)
                update({ ...draft!, alternative_id: e.target.value || null, contact: null })
              }}>
                <option value="">{alternatives.length ? "选择对象或填写纠正说明" : "无匹配对象，可填写说明"}</option>
                {draft?.alternative_id && !alternatives.some(a => a.item_id === draft.alternative_id) && <option value={draft.alternative_id}>{draft.alternative_id}</option>}
                {alternatives.map(a => <option key={a.item_id} value={a.item_id}>{a.label} · {coordinateText(a.coordinates)}</option>)}
              </select>
              {draft?.alternative_id && <button className="ghost-button" onClick={() => setPreviewId(draft.alternative_id!)}>定位所选对象</button>}
            </>}
            {draft && (correcting || draft.action === "confirm") && <label>
              {correcting ? "与所选对象的接线" : "当前接线"}
              <select value={draft.contact ?? ""} disabled={correcting && !draft.alternative_id}
                onChange={e => update({ ...draft, contact: e.target.value as Decision["contact"] || null })}>
                <option value="">未判断</option>
                {Object.entries(contactLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
              </select>
            </label>}
            {draft && <textarea aria-label="标注说明" placeholder={correcting ? "未选对象时请填写纠正说明" : "说明（可选）"} rows={2}
              maxLength={2000} value={draft.note ?? ""} onChange={e => update({ ...draft, note: e.target.value })} />}
            <div className="cov-row">
              <button className="primary-button" disabled={!canSave || !dirty} onClick={() => draft && save(draft)}>保存标注</button>
              {dirty && <button className="ghost-button" onClick={() => { setPreviewId(item.item_id); update(item.decision) }}>放弃修改</button>}
              {item.decision && !dirty && <button className="ghost-button" onClick={() => save({ action: "undo" })}>撤回标注</button>}
            </div>
            <span className="muted">{busy ? "正在处理…" : dirty ? "请保存或放弃修改后再切换对象。" : "标注保存在本机，原校验结果保持不变。"}</span>
          </fieldset>}
          {(!automatic || editing || !!detail.history?.length) && <Learning detail={detail} />}
        </>}
      </div>
    </div>
  )
}


export function CoverageReview(props: Props) {
  const { projectId, runId, onClose } = props
  const dialog = useRef<HTMLDialogElement>(null)
  const [query, setQuery] = useState(defaultReviewQuery)
  const [page, setPage] = useState<CoveragePage>()
  const [index, setIndex] = useState(0)
  const [locked, setLocked] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState("")
  const [notice, setNotice] = useState("")
  const blocked = locked || exporting
  const selected = page?.items[index]
  const machine = page?.machine_summary
  const machineQueue = query.decisionFilter.startsWith("machine_")
  const candidateQueue = query.decisionFilter.startsWith("candidate_")
  const queue = page?.candidate_summary
  const sheets = new Map(page?.sheets?.map(sheet => [sheet.sheet_id, sheet]))
  const label = (item: CoverageItem) => sheetName(sheets.get(item.sheet_id), item.sheet_id)
  const native = desktopApi.isNative()
  const publishSummary = useEffectEvent(props.onSummary)

  useEffect(() => {
    const el = dialog.current!
    el.showModal()
    return () => el.close()
  }, [])

  useEffect(() => {
    if (!native) return
    let stale = false
    setLoading(true)
    setError("")
    const timer = window.setTimeout(() => {
      desktopApi.loadResultCoverage({ projectId, runId }, { ...query, search: query.search.trim() }).then(next => {
        if (stale) return
        if (next.available && query.offset > 0 && next.total <= query.offset) {
          setQuery({ ...query, offset: Math.max(0, query.offset - query.limit) })
          return
        }
        setPage(next)
        if (next.candidate_summary) publishSummary(next.candidate_summary)
        setIndex(current => Math.max(0, Math.min(current, next.items.length - 1)))
        setLoading(false)
      }).catch(e => {
        if (!stale) {
          setLoading(false)
          setError(String(e))
        }
      })
    }, query.search ? 240 : 60)
    return () => { stale = true; window.clearTimeout(timer) }
  }, [native, projectId, runId, query])

  useEffect(() => {
    if (!loading) dialog.current?.querySelector(".cov-list [aria-current=true]")?.scrollIntoView({ block: "nearest" })
  }, [index, loading])

  function filter(patch: Partial<CoverageQuery>, row = 0) {
    setNotice("")
    setIndex(row)
    setQuery(coverageFilter(query, patch))
  }

  function move(step: number) {
    const next = index + step
    if (next < 0) filter({ offset: query.offset - query.limit }, query.limit - 1)
    else if (next >= (page?.items.length ?? 0)) filter({ offset: query.offset + query.limit })
    else { setNotice(""); setIndex(next) }
  }

  async function exportLearning() {
    setExporting(true)
    setNotice("")
    try {
      const result = await desktopApi.exportCoverageLearning({ projectId, runId })
      if (result) setNotice(`已导出项目知识 ${result.counts.knowledge} 条、样本 ${result.counts.samples} 条、排序样本 ${result.counts.ranking_groups} 组 · 冲突 ${result.counts.conflicts} 处 · ${result.path}`)
    } catch (e) {
      setNotice("导出失败 · " + String(e))
    } finally {
      setExporting(false)
    }
  }

  return (
    <dialog className="cov-dialog" ref={dialog} aria-label="识别覆盖" onCancel={e => { e.preventDefault(); if (!blocked) onClose() }}>
      <header className="cov-row">
        <strong>识别覆盖</strong>
        <span className="cov-id" title={projectId + " / " + runId}>{projectId} / {runId}</span>
        {page?.available && <button className="ghost-button" disabled={blocked} onClick={exportLearning}>
          {exporting ? "正在导出…" : "导出项目知识与样本"}
        </button>}
        <button className="ghost-button" disabled={blocked} onClick={onClose}>返回问题</button>
      </header>
      {notice && <div className="cov-notice" role="status">{notice}</div>}
      {!native ? <div className="empty-state">请在桌面客户端打开本机校验记录，查看图纸并标注。</div>
        : page && !page.available ? <div className="empty-state">此批次未保存识别覆盖明细，请使用当前版本重新校验项目。</div>
        : <>
          {queue && <fieldset className="cov-filters cov-tasks" disabled={blocked} aria-label="端口核对">
            <strong>候选端口</strong>
            {(Object.keys(candidateViews) as Array<keyof typeof candidateViews>).map(key =>
              <button key={key} className="ghost-button" aria-pressed={query.decisionFilter === "candidate_" + key}
                onClick={() => filter({ ...initialCoverageQuery, decisionFilter: "candidate_" + key })}>
                {candidateViews[key]} {key === "all" ? queue.total : queue[key]}
              </button>)}
            <button className="ghost-button" aria-pressed={!query.decisionFilter && !query.statusFilter && !query.kind}
              onClick={() => filter(initialCoverageQuery)}>全部观测</button>
            <span className="muted">只核实图上端口和引线，正式告警单独保留</span>
          </fieldset>}
          {page && <details className="cov-metrics">
            <summary>识别覆盖与模型详情{queue && queue.automatic > 0 &&
              `　自动核实中含 ${queue.internal} 个内部针脚、${queue.path} 条多段路径`}</summary>
            {queue && <div className="cov-summary">
              <span>自动核实中，{queue.lead_expert} 项由方向模型核对，{queue.text_expert} 项由文字模型核对，范围有重叠。</span>
              {Object.entries(queue.reasons).map(([key, n]) => <span key={key}>{reasonName(key)} {n} 项</span>)}
            </div>}
            <CoverageSummary page={page} blocked={blocked}
              select={decisionFilter => filter({ ...initialCoverageQuery, decisionFilter })} />
          </details>}
          {machine?.status === "invalid" && <div className="cov-notice">机器预标文件无法读取，仍可人工标注。</div>}
          {machine?.status === "unmatched" && <div className="cov-notice">机器预标与当前批次无匹配项，仍可人工标注。</div>}
          {machine?.status === "ready" && !candidateQueue && <fieldset className="cov-filters" disabled={blocked} aria-label="项目机器预标">
            <strong>机器预标 · 项目匹配 {machine.matched}</strong>
            {(Object.keys(machineLabels) as (keyof typeof machineLabels)[]).map(key =>
              <button key={key} className={key === "unanimous_without_records" ? "ghost-button cov-subset" : "ghost-button"}
                aria-pressed={query.decisionFilter === "machine_" + key}
                onClick={() => filter({ ...initialCoverageQuery, decisionFilter: "machine_" + key })}>
                {machineLabels[key]} {machine[key]}
              </button>)}
            <span className="muted">仅筛未标注和存疑项，冲突优先。{machine.stale > 0 && `已忽略未匹配的 ${machine.stale} 项。`}</span>
          </fieldset>}
          <fieldset className="cov-filters" disabled={blocked}>
            <select aria-label="对象类型" value={query.kind} onChange={e => filter({
              kind: e.target.value, statusFilter: e.target.value === "wire" && query.statusFilter === "candidate" ? "" : query.statusFilter,
            })}>
              <option value="">全部对象</option><option value="port">端口</option><option value="wire">线段</option>
            </select>
            <select aria-label="识别状态" value={query.statusFilter} onChange={e => filter({
              statusFilter: e.target.value, kind: e.target.value === "candidate" ? "port" : query.kind,
            })}>
              <option value="">全部识别状态</option>
              {Object.entries(coverageLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
            <select aria-label="标注状态" value={query.decisionFilter} onChange={e => filter({ decisionFilter: e.target.value })}>
              <option value="">全部标注状态</option><option value="pending">无人工标注</option><option value="reviewed">已标注</option>
              <optgroup label="候选端口">
                {Object.entries(candidateViews).map(([key, name]) => <option key={key} value={"candidate_" + key}>{name}</option>)}
              </optgroup>
              <optgroup label="识别核对">
                <option value="contact_role">已定位的开关触点</option>
                <option value="ranker_difference">排序分歧或未定位</option>
                <option value="ranker_no_reference">缺可用文字引用</option>
                <option value="ranker_tied">首位候选并列</option>
                <option value="ranker_multi_lead">多引线针脚排序</option>
                <option value="ranker_local_pin">仅有局部针号</option>
                <option value="ranker_symbol_display">仅有图块标注</option>
                <option value="ranker_view_changed">综合评分后首选变化</option>
              </optgroup>
              {(machine?.status === "ready" || machineQueue) && <optgroup label="预标待复核">
                {Object.entries(machineLabels).map(([key, label]) =>
                  <option key={key} value={"machine_" + key}>预标 · {label}</option>)}
              </optgroup>}
              {Object.entries(actionLabels).filter(([key]) => key !== "undo").map(([key, label]) => <option key={key} value={key}>{label}</option>)}
            </select>
            <select aria-label="图纸" value={query.sheetId} onChange={e => filter({ sheetId: e.target.value })}>
              <option value="">全部图纸</option>
              {Array.from(sheets.values()).map(s => <option key={s.sheet_id} value={s.sheet_id}>{sheetName(s, s.sheet_id)}</option>)}
            </select>
            <input aria-label="搜索对象" placeholder="搜索端子号、句柄或 ID" value={query.search} onChange={e => filter({ search: e.target.value })} />
            <button className="ghost-button" onClick={() => filter(defaultReviewQuery)}>重置</button>
          </fieldset>
          {error ? <div role="alert" className="cov-notice diagnostic-error">{error} <button className="ghost-button" onClick={() => setQuery({ ...query })}>重试</button></div>
            : loading ? <div className="empty-state" role="status">正在读取识别覆盖…</div>
            : !selected || !page ? <div className="empty-state">
              {query.decisionFilter === "candidate_pending" && queue?.pending === 0
                ? queue.total ? "候选端口已处理完。可抽查自动核实项，或返回查看接线问题。" : "本项目没有候选端口。可查看全部观测或返回接线问题。"
                : "没有符合条件的对象，可调整筛选。"}
            </div>
            : <div className="cov-main">
              <div className="cov-queue">
                <div className="cov-row">
                  <strong>{candidateQueue ? `候选端口 ${page.total} 项` : machineQueue ? `待复核 ${page.total} · 存疑 ${page.reviewed_count}` : `已标注 ${page.reviewed_count} / ${page.total}`}</strong>
                  <span className="muted">筛选范围</span>
                </div>
                {!machineQueue && !candidateQueue && <progress aria-label="筛选范围标注进度" value={page.reviewed_count} max={page.total} />}
                <div className="cov-list">
                  {page.items.map((item, i) => (
                    <button key={item.item_id} aria-current={index === i} disabled={blocked} onClick={() => { setNotice(""); setIndex(i) }}>
                      <span>{query.offset + i + 1} · {item.machine_prelabel && machineQueue ? machineItemLabel(item.machine_prelabel) : coverageLabels[item.coverage_status] ?? item.coverage_status} · {item.decision ? actionLabels[item.decision.action] : item.candidate_decision?.status === "automatic" ? "自动核实" : candidateQueue ? "待复核" : "无人工标注"}</span>
                      {(!item.decision || item.candidate_decision?.reason === "human_conflict") && item.candidate_decision?.status === "review" && <span className="cov-reason" title={reasonName(item.candidate_decision.reason)}>
                        {item.lead_trace?.gap ? `偏移 ${item.lead_trace.gap.distance} · 原生记录 ${item.lead_trace.gap.registered}` : reasonName(item.candidate_decision.reason)}
                      </span>}
                      <strong title={itemName(item)}>{itemName(item)}</strong>
                      {item.pin_binding && <span>{bindingLabels[item.pin_binding.relation]}
                        {item.pin_binding.device && " · 所属设备 " + item.pin_binding.device.value}
                        {item.pin_binding.net?.comparison.status === "confirmed" && " · 跨页一致"}
                      </span>}
                      {item.pin_binding?.contact_role?.captions?.[0] && <span>{item.pin_binding.contact_role.captions[0].text}</span>}
                      {item.label_ranking?.status === "missing_target" && <span>未定位原生引用文字</span>}
                      {item.label_ranking?.status === "no_reference" && <span>{referenceGapLabels[item.label_ranking.reason]}</span>}
                      {item.label_ranking?.status === "tied" && <span>候选并列 · {item.label_ranking.candidates.map(c => c.value).join("、")}</span>}
                      {item.label_ranking?.local_pin && item.label_ranking.status !== "missing_target" &&
                        <span>{rankingSubject(item.label_ranking)} {item.label_ranking.native} · 缺设备标签</span>}
                      {item.label_ranking?.symbol_display && item.label_ranking.status !== "missing_target" &&
                        <span>{rankingSubject(item.label_ranking)} {item.label_ranking.native} · {item.label_ranking.status === "symbol_reference" ? "引线未核实" : "缺针号"}</span>}
                      {!!item.label_ranking?.lead_count && <span>同一针脚 · {item.label_ranking.lead_count} 条引线</span>}
                      {item.label_ranking?.status === "ranked" && item.label_ranking.view_changed &&
                        <span>{rankingSubject(item.label_ranking)} · 综合评分首选 {item.label_ranking.top}</span>}
                      {item.label_ranking?.status === "ranked" && !item.label_ranking.agrees && <span>文字排序与原生引用分歧</span>}
                      <span title={label(item)}>{label(item)}</span>
                      <span>{coordinateText(item.coordinates)}</span>
                    </button>
                  ))}
                </div>
                <div className="cov-row">
                  <button className="ghost-button" disabled={blocked || !query.offset} onClick={() => filter({ offset: query.offset - query.limit })}>上页</button>
                  <button className="ghost-button" disabled={blocked || query.offset + index === 0} onClick={() => move(-1)}>上一条</button>
                  <button className="ghost-button" disabled={blocked || query.offset + index + 1 >= page.total} onClick={() => move(1)}>下一条</button>
                  <button className="ghost-button" disabled={blocked || query.offset + query.limit >= page.total} onClick={() => filter({ offset: query.offset + query.limit })}>下页</button>
                </div>
              </div>
              <ReviewItem key={selected.item_id} context={props} title={label(selected)} item={selected} lock={setLocked}
                openRelated={(kind, search) => filter({ ...initialCoverageQuery, kind, search, sheetId: selected.sheet_id })}
                onSaved={next => {
                  setNotice((next.item.decision ? "已保存 · " : "已撤回 · ") + itemName(next.item))
                  setLoading(true)
                  setQuery({ ...query })
                }} />
            </div>}
        </>}
    </dialog>
  )
}
