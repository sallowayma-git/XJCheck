import { useEffect, useEffectEvent, useRef, useState } from "react"
import { desktopApi } from "../lib/desktopApi"
import { resolveSheetName } from "../lib/issueLocations"
import {
  actionLabels, contactLabels, coordinateText, coverageLabels, initialCoverageQuery, itemName, reasonLabels,
  bindingLabels, contactRoleName, coverageFilter, machineItemLabel, machineLabels,
  candidateViews, diagnostics, defaultReviewQuery, reviewReasons, contactVersion, leadGuidance, reviewQuestion, recognitionNotes,
  type CoveragePage, type CoverageRun, type CoverageQuery, type CoverageDetail, type CoverageItem,
  type CoverageSheet, type Decision, type Alternative, type ContactRole,
} from "../lib/coverage"
import { LocationPreviewPane, type LocationPreviewPaneProps } from "./LocationPreviewPane"
import { networkOutcome, referenceGapLabels } from "../lib/terminalRanker"
import { MachineProposal } from "./MachineProposal"
import "./CoverageReview.css"

type Props = CoverageRun & Pick<LocationPreviewPaneProps, "clientSessionId" | "clientSessionEpoch" | "previewMode"> & {
  onSummary: (summary: NonNullable<CoveragePage["candidate_summary"]>) => void
  issueId?: string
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

function groupRows(page: CoveragePage) {
  let start = 0
  return (page.group_sizes ?? [page.items.length]).map(size => {
    const group = { start, items: page.items.slice(start, start + size) }
    start += size
    return group
  })
}

function CoverageSummary({ page, blocked, select }: { page: CoveragePage; blocked: boolean; select: (v: string) => void }) {
  const pins = page.summary?.pin_bindings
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

const priorityLabels = { conflict: "冲突或拦截", destination: "已有去向", unknown: "证据不足" }

function Destinations({ item }: { item: CoverageItem }) {
  if (item.decision) return null
  return leadGuidance(item).map(row => (
    <span key={row.label} className="cov-destination" data-conflict={item.lead_trace?.comparison === "conflict"}>
      <b>{row.label}</b>　{row.text}
    </span>
  ))
}

function queueLabel(item: CoverageItem) {
  const queue = item.candidate_decision?.queue
  return queue && { pending: "需要判断", diagnostic: "诊断 · 未核实", attached: "关联告警 · 未核实", excluded: "内部连接 · 已排除" }[queue]
}

function CandidateCheck({ item, openRelated, locked }: { item: CoverageItem; openRelated: OpenRelated; locked: boolean }) {
  if (item.coverage_status !== "candidate") return null
  const result = item.candidate_decision
  const trace = item.lead_trace
  const automatic = result?.status === "automatic" && !item.decision
  return <div className={automatic ? "cov-rank-hint" : "cov-clue"}>
    <strong>{result?.reason === "human_conflict" ? "相关人工意见需要核对" : item.decision ? "已记录人工意见" : automatic ? "自动核实 · 无需操作" : queueLabel(item) ?? "请核对"}</strong>
    <div>{item.decision && result?.reason !== "human_conflict" ? decisionText(item.decision) : reviewQuestion(item) ?? reasonName(result?.reason ?? "trace_unavailable")}</div>
    {result?.queue === "diagnostic" && result.category !== "no_lead" &&
      <div>尚缺依据 · {reasonName(result.reason)}</div>}
    <Destinations item={item} />
    {!!(trace?.geometry?.terminals?.length || trace?.cad?.terminals?.length) &&
      <small className="cov-key"><b>○ {result?.reason === "model_conflict" ? "模型候选" : "图面"}</b>　<b>□ 原生记录</b>　红圈为本端</small>}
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
    {trace?.gap && <div>导线 {trace.gap.wire_handle} 的线端与原生记录所指的 {trace.gap.registered} 相距 {trace.gap.distance} 个绘图单位。{automatic ? "已核实去向，保留原始间隙。" : "请查看是否存在间隙。"}</div>}
    {trace?.gap?.same_offset && <div>同一符号的另一接点相对导线 {trace.gap.same_offset.wire_handle} 也偏移了相同距离和方向（X {trace.gap.same_offset.dx}，Y {trace.gap.same_offset.dy}）。保留原始坐标和电气网络。</div>}
    {(trace?.status === "verified" || trace?.status === "offset") && <>
      <div>{trace.device?.value && `设备 ${trace.device.value} · `}{item.pin_binding?.component?.identity || `本地针脚 ${item.pin_binding?.local_number}`} → <strong>{trace.peer?.identity}</strong></div>
      <div>引线 {trace.path?.map(step => step.handle).join(" → ")}{trace.source_handle && ` · 原生记录 ${trace.source_handle}`}</div>
      {trace.witness_handle && <div>此线没有独立接线记录。图面两端均落在针脚上，另有导线 {trace.witness_handle} 的原生记录和 {trace.witness_sheet} 的跨页引用指向同一接点。</div>}
      {trace.strip_pointer && <div>{trace.strip_pointer.sheet_id} 端子表 {trace.strip_pointer.name}（行 {trace.strip_pointer.row}）也回指这个针脚。</div>}
      {trace.path?.some(step => step.junction) && <div>经过图上接点 {trace.path.filter(s => s.junction).map(s => s.junction).join("、")}</div>}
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
  if (result.status === "verified_reference") return <section className="cov-rank-hint">
    对端标注 {result.native}（{result.native_handle}）距针脚 {result.distance.toFixed(3)} 个绘图单位。
  </section>
  if (result.status === "no_reference") return <section className="cov-clue">{referenceGapLabels[result.reason]}</section>
  if (result.status === "missing_target") return <section className="cov-clue">
    {result.distance != null ? `引用文字 ${result.native} 距针脚 ${result.distance.toFixed(3)} 个绘图单位，超出搜索范围。`
      : "未找到唯一的原生引用文字，请核对原图。"}
  </section>
  return null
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
      : pin.local_number && !reviewQuestion(item) && <div>{item.candidate_decision?.status === "automatic"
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
    {pin.reason && !reviewQuestion(item) && item.lead_trace?.status !== "verified" && <div>{pinReasons[pin.reason] || "接线依据不足"}</div>}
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
      {recognitionNotes(item).map(text => <div key={text}>{text}</div>)}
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
  const optional = automatic || (!item.decision && !!queueLabel(item) && item.candidate_decision?.queue !== "pending")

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
          {detail.item.candidate_decision && (detail.item.label_ranking || detail.item.machine_prelabel) ? <details className="cov-model-details">
            <summary>查看文字和预标依据</summary>
            <RankingHint item={detail.item} />
            {detail.item.machine_prelabel && <MachineProposal hint={detail.item.machine_prelabel} />}
          </details> : <>
            <RankingHint item={detail.item} />
            {detail.item.machine_prelabel && <MachineProposal hint={detail.item.machine_prelabel} />}
          </>}
          {optional && <button className="ghost-button" disabled={dirty || busy}
            aria-expanded={editing} onClick={() => setEditing(value => !value)}>
            {editing ? "收起标注表单" : automatic ? "纠正自动核实结果" : "添加人工意见"}
          </button>}
          {(!optional || editing) && <fieldset disabled={busy}>
            <legend>人工标注 · {item.decision ? decisionText(item.decision) : item.candidate_decision?.status === "automatic" ? "可选纠正" : optional ? "可选" : "待判断"}</legend>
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
          {(!optional || editing || !!detail.history?.length) && <Learning detail={detail} />}
        </>}
      </div>
    </div>
  )
}


export function CoverageReview(props: Props) {
  const { projectId, runId, onClose } = props
  const dialog = useRef<HTMLDialogElement>(null)
  const [query, setQuery] = useState<CoverageQuery>(props.issueId
    ? { ...defaultReviewQuery, decisionFilter: "candidate_attached", search: props.issueId }
    : defaultReviewQuery)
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
  const diagnosticView = query.decisionFilter === "candidate_diagnostic" || query.decisionFilter.startsWith("candidate_diag_")
  const queue = page?.candidate_summary
  const pageTotal = page?.problem_count ?? page?.total ?? 0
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
        if (next.available && query.offset > 0 && (next.problem_count ?? next.total) <= query.offset) {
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
    if (loading) return
    const button = dialog.current?.querySelector(".cov-list [aria-current=true]")
    const group = button?.closest("details")
    if (group) group.open = true
    button?.scrollIntoView({ block: "nearest" })
  }, [index, loading])

  function filter(patch: Partial<CoverageQuery>, row = 0) {
    setNotice("")
    setIndex(row)
    setQuery(coverageFilter(query, patch))
  }

  function move(step: number) {
    const next = index + step
    if (next < 0) filter({ offset: query.offset - query.limit }, Number.MAX_SAFE_INTEGER)
    else if (next >= (page?.items.length ?? 0)) filter({ offset: query.offset + query.limit })
    else { setNotice(""); setIndex(next) }
  }

  async function exportLearning() {
    setExporting(true)
    setNotice("")
    try {
      const result = await desktopApi.exportCoverageLearning({ projectId, runId })
      if (result) setNotice(`已导出判断历史 ${result.counts.judgments ?? 0} 条、项目知识 ${result.counts.knowledge} 条、样本 ${result.counts.samples} 条、排序样本 ${result.counts.ranking_groups} 组 · 冲突 ${result.counts.conflicts} 处 · ${result.path}`)
    } catch (e) {
      setNotice("导出失败 · " + String(e))
    } finally {
      setExporting(false)
    }
  }

  return (
    <dialog className="cov-dialog" ref={dialog} aria-label="识别覆盖" onCancel={e => { e.preventDefault(); if (!blocked) onClose() }}>
      <header className="cov-row">
        <strong>{!queue ? "识别覆盖" : diagnosticView ? "诊断 · 未核实"
          : query.decisionFilter === "candidate_attached" ? "告警关联端口"
          : query.decisionFilter === "candidate_pending" ? `需要你判断的问题 ${queue.problems ?? queue.pending} 个`
          : "识别覆盖"}</strong>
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
          {page?.available && page.summary?.neural_ranker?.lead_checks?.version !== contactVersion &&
            <div className="cov-notice" role="status">这是旧版分析结果。请重新分析项目，才能查看图面去向、原生记录互证和新的自动核实结论。</div>}
          {queue && <fieldset className="cov-filters cov-tasks" disabled={blocked} aria-label="端口核对">
            <strong>端口</strong>
            {(Object.keys(candidateViews) as Array<keyof typeof candidateViews>).map(key =>
              <button key={key} className={key === "diagnostic" ? "ghost-button cov-secondary" : "ghost-button"}
                aria-pressed={key === "diagnostic" ? diagnosticView : query.decisionFilter === "candidate_" + key}
                onClick={() => filter({ ...initialCoverageQuery, decisionFilter: "candidate_" + key })}>
                {candidateViews[key]} {key === "all" ? queue.total : key === "pending" ? queue.problems ?? queue.pending : queue[key] ?? 0}
              </button>)}
            <button className="ghost-button" aria-pressed={!query.decisionFilter && !query.statusFilter && !query.kind}
              onClick={() => filter(initialCoverageQuery)}>全部观测</button>
            <span className="muted">{networkOutcome([queue.network])}</span>
          </fieldset>}
          {diagnosticView && queue && <fieldset className="cov-filters cov-categories" disabled={blocked}>
            <span>仅供查阅</span>
            {Object.entries(diagnostics).map(([key, name]) =>
              <button key={key} className="ghost-button" aria-pressed={query.decisionFilter === "candidate_diag_" + key}
                onClick={() => filter({ ...defaultReviewQuery, decisionFilter: "candidate_diag_" + key })}>
                {name} {queue.diagnostics?.[key] ?? 0}
              </button>)}
          </fieldset>}
          {page && <details className="cov-metrics">
            <summary>识别覆盖与证据分类{queue && queue.automatic > 0 &&
              `　自动核实中含 ${queue.internal} 个内部针脚、${queue.path} 条多段路径`}</summary>
            {queue && <div className="cov-summary">
              {!!queue.excluded && <span>已排除同装置内部连接 {queue.excluded} 项</span>}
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
                {Object.entries(diagnostics).map(([key, name]) => <option key={key} value={"candidate_diag_" + key}>诊断 · {name}</option>)}
              </optgroup>
              <optgroup label="识别核对">
                <option value="contact_role">已定位的开关触点</option>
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
                ? "没有待判断项。诊断中的端口尚未核实，可按需查阅。"
                : "没有符合条件的对象，可调整筛选。"}
            </div>
            : <div className="cov-main">
              <div className="cov-queue">
                <div className="cov-row">
                  <strong>{page.group_sizes ? `${pageTotal} 个问题 · ${page.total} 项` : candidateQueue ? `候选端口 ${page.total} 项` : machineQueue ? `待复核 ${page.total} · 存疑 ${page.reviewed_count}` : `已标注 ${page.reviewed_count} / ${page.total}`}</strong>
                  <span className="muted">筛选范围</span>
                </div>
                {!machineQueue && !candidateQueue && <progress aria-label="筛选范围标注进度" value={page.reviewed_count} max={page.total} />}
                <div className="cov-list">
                  {groupRows(page).map(({ start, items }, groupIndex) => {
                    const first = items[0]
                    const buttons = items.map((item, j) => {
                      const i = start + j
                      return (
                        <button key={item.item_id} aria-current={index === i} disabled={blocked} onClick={() => { setNotice(""); setIndex(i) }}>
                          <span>{page.group_sizes ? `${j + 1}/${items.length}` : query.offset + i + 1} · {item.machine_prelabel && machineQueue ? machineItemLabel(item.machine_prelabel) : coverageLabels[item.coverage_status] ?? item.coverage_status} · {item.decision ? actionLabels[item.decision.action] : item.candidate_decision?.status === "automatic" ? "自动核实" : queueLabel(item) ?? "无人工标注"}</span>
                          {(!item.decision || item.candidate_decision?.reason === "human_conflict") && item.candidate_decision?.status === "review" && <span className="cov-reason" title={reasonName(item.candidate_decision.reason)}>
                            {item.lead_trace?.gap ? `偏移 ${item.lead_trace.gap.distance} · 原生记录 ${item.lead_trace.gap.registered}` : reviewQuestion(item) ?? reasonName(item.candidate_decision.reason)}
                          </span>}
                          <strong title={itemName(item)}>{itemName(item)}</strong>
                          {item.pin_binding && <span>{bindingLabels[item.pin_binding.relation]}
                            {item.pin_binding.device && " · 所属设备 " + item.pin_binding.device.value}
                            {item.pin_binding.net?.comparison.status === "confirmed" && " · 跨页一致"}
                          </span>}
                          {item.pin_binding?.contact_role?.captions?.[0] && <span>{item.pin_binding.contact_role.captions[0].text}</span>}
                          {item.label_ranking?.status === "missing_target" && <span>未定位原生引用文字</span>}
                          {item.label_ranking?.status === "no_reference" && <span>{referenceGapLabels[item.label_ranking.reason]}</span>}
                          <Destinations item={item} />
                          {item.lead_trace?.gap && item.candidate_decision?.status === "automatic" &&
                            <span>实际偏移 {item.lead_trace.gap.distance}</span>}
                          <span title={label(item)}>{label(item)}</span>
                          <span>{coordinateText(item.coordinates)}</span>
                        </button>
                      )
                    })
                    if (!page.group_sizes) return buttons
                    const reason = first.decision && first.candidate_decision?.reason !== "human_conflict"
                      ? "human_uncertain" : first.candidate_decision?.reason
                    return <details key={first.item_id} className="cov-problem" open={index >= start && index < start + items.length}>
                      <summary>{query.offset + groupIndex + 1} · {first.definition || "未命名符号"} · 针脚 {first.pin_binding?.local_number || "未知"} · {items.length} 项
                        <span>{first.review_priority && <b data-priority={first.review_priority}>{priorityLabels[first.review_priority]}　</b>}
                          {reason === "human_uncertain" ? reasonName(reason) : reviewQuestion(first) ?? reasonName(reason)}</span>
                      </summary>
                      {buttons}
                    </details>
                  })}
                </div>
                <div className="cov-row">
                  <button className="ghost-button" disabled={blocked || !query.offset} onClick={() => filter({ offset: query.offset - query.limit })}>上页</button>
                  <button className="ghost-button" disabled={blocked || query.offset + index === 0} onClick={() => move(-1)}>上一条</button>
                  <button className="ghost-button" disabled={blocked || index + 1 >= page.items.length && query.offset + query.limit >= pageTotal} onClick={() => move(1)}>下一条</button>
                  <button className="ghost-button" disabled={blocked || query.offset + query.limit >= pageTotal} onClick={() => filter({ offset: query.offset + query.limit })}>下页</button>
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
