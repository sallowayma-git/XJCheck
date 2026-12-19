import { useLayoutEffect, useRef, useState, type ReactNode } from "react"
import type { FlowDisplay } from "../lib/processFlow"
import type { RecentProject } from "../types"
import "./AuditFlowDiagram.css"

type ProjectRow = {
  project: RecentProject
  coverage: string
  deleted: boolean
  busy: boolean
}

type Props = {
  flow: FlowDisplay
  inputName: string
  projects: ProjectRow[]
  onOpen: (project: RecentProject, coverage?: boolean) => void
}

type Stage = FlowDisplay["stage"]

function Heading({ icon, title, children }: { icon: ReactNode; title: string; children?: ReactNode }) {
  return (
    <div className="flow-label">
      <span className="flow-icon" aria-hidden="true">{icon}</span>
      <strong>{title}</strong>
      {children}
    </div>
  )
}

// The model comparison has no path to the issue list. Only global checks
// can send a wire finding to both the list and the candidate review queue.
function Connections({ split, left, right }: { split?: boolean; left: boolean; right: boolean }) {
  return (
    <div className="flow-links" aria-hidden="true">
      <svg viewBox="0 0 100 24" preserveAspectRatio="none">
        <path className={left ? "live" : ""} d={split ? "M50 0 V6 Q50 10 48 10 H32 Q30 10 30 15 V24" : "M30 0 V24"} />
        <path className={right ? "live" : ""} d={split ? "M50 0 V6 Q50 10 52 10 H78 Q80 10 80 15 V24" : "M80 0 V24"} />
        {!split && <path className={left ? "live" : ""} d="M80 0 V6 Q80 11 78 11 H45 Q43 11 43 16 V24" />}
      </svg>
      <i className={left ? "live" : ""} style={{ left: "30%" }} />
      <i className={right ? "live" : ""} style={{ left: "80%" }} />
      {!split && <i className={left ? "live" : ""} style={{ left: "43%" }} />}
    </div>
  )
}

function OpenButton({ row, coverage, onOpen, children }: {
  row: ProjectRow; coverage?: boolean; onOpen: Props["onOpen"]; children: ReactNode
}) {
  return (
    <button type="button" className="flow-open" disabled={row.deleted || row.busy}
      title={row.project.project_name} onClick={() => onOpen(row.project, coverage)}>
      {row.deleted ? "记录已删除" : children}
      {!row.deleted && <span aria-hidden="true">›</span>}
    </button>
  )
}

export function AuditFlowDiagram({ flow, inputName, projects, onOpen }: Props) {
  const { rank, queue, complete, failure, running, stage, auditDone } = flow
  const scroll = useRef<HTMLDivElement>(null)
  const queueNode = useRef<HTMLDivElement>(null)
  const [jump, setJump] = useState<"results" | "start" | null>(null)
  useLayoutEffect(() => {
    const region = scroll.current
    if (!region || !complete) return
    const update = () => {
      const extent = region.scrollHeight - region.clientHeight
      const atQueue = queueNode.current && queueNode.current.getBoundingClientRect().top
        <= region.getBoundingClientRect().top + 8
      setJump(extent < 3 ? null : atQueue || region.scrollTop >= extent - 2 ? "start" : "results")
    }
    const observer = new ResizeObserver(update)
    observer.observe(region)
    for (const child of region.children) observer.observe(child)
    region.addEventListener("scroll", update)
    update()
    return () => {
      observer.disconnect()
      region.removeEventListener("scroll", update)
    }
  }, [complete, projects.length])

  function jumpToSection() {
    const region = scroll.current
    if (!region || !queueNode.current) return
    region.scrollTop = jump === "start" ? 0 : region.scrollTop
      + queueNode.current.getBoundingClientRect().top - region.getBoundingClientRect().top - 6
    region.focus({ preventScroll: true })
  }

  const active = (...ids: Stage[]) => running && ids.includes(stage)
  const single = complete && projects.length === 1 ? projects[0] : null
  const status = failure || (complete ? flow.failed ? "有读取失败" : "已完成" : running ? flow.stageLabel : "等待开始")
  const issueReady = auditDone && !failure
  const local = failure ? "核对未完成" : rank.active ? "正在本机核对" : rank.local
  const pending = failure ? "未生成最终结果" : complete ? "未提供候选统计"
    : stage === "render" ? "正在核对人工记录" : "等待全局校验与人工记录"
  const inputTitle = inputName || "等待读取项目"
  const queueNotes = queue && [
    queue.auditConflicts && `${queue.auditConflicts} 项涉及接线告警`,
    queue.humanConflicts && `${queue.humanConflicts} 项与人工记录有分歧`,
  ].filter(Boolean).join(" · ")
  return (
    <article className="panel process-flow panel-pad" aria-labelledby="flow-heading">
      <div className="flow-heading">
        <h3 id="flow-heading">识别与校验流程</h3>
        {complete && jump && <button className="flow-open" type="button" onClick={jumpToSection}>
          {jump === "results" ? "查看分流 ↓" : "回到开头 ↑"}
        </button>}
        <span role="status" className={`flow-status ${failure || flow.failed ? "failed" : complete ? "complete" : running ? "running" : ""}`}>{status}</span>
      </div>
      <div ref={scroll} className="flow-stage" tabIndex={0} role="region" aria-label="图纸识别、双模型核对与全局接线校验">
        <div className="flow-diagram">
          <div className="flow-node flow-input" data-active={active("scan", "convert")}>
            <Heading icon={<IconSheets />} title={inputTitle}>
              <span>{flow.sheets ? `${flow.sheets} 张图纸` : running ? "扫描中" : "图纸输入"}</span>
            </Heading>
            {active("convert") && flow.page && (
              <span key={flow.page.id} className="flow-page" title={flow.page.name}>
                {flow.page.order != null ? `第 ${flow.page.order} 页 · ` : ""}{flow.page.name}
              </span>
            )}
          </div>
          <div className="flow-arrow" data-live={active("convert", "extract")} aria-hidden="true" />
          <div className="flow-node flow-engines" data-active={active("extract", "pair")} role="group" aria-label="识别与按需补充">
            <div className="flow-native"><IconChip /><strong>SuperWORKS</strong><span>原生连接</span></div>
            <div><strong>V1</strong><span>图纸与表格补识</span></div>
            <div><strong>V2</strong><span>端口几何辅助</span></div>
          </div>
          <div className="flow-arrow" data-live={active("pair")} aria-hidden="true" />
          <div className="flow-node flow-pair" data-active={active("pair") || (active("rank") && !rank.active && !rank.received)}>
            <Heading icon={<IconMerge />} title="证据协调">
              {flow.pairs !== null && <span>识别配对 {flow.pairs} 组</span>}
            </Heading>
            <div className="flow-path">物理针脚 <span>→</span> 连续引线 <span>→</span> 对端号码</div>
          </div>
          <Connections split left={rank.active} right={active("audit")} />
          <div className="flow-node flow-experts" data-active={rank.active}>
            <Heading icon={<IconNetwork />} title="端侧神经网络">
              {rank.partial && !rank.active && rank.received > 0 && <span>数据不全</span>}
            </Heading>
            <div className="flow-models">
              <div title={rank.textVersion || undefined}>
                <strong>文字模型</strong>
                <span>{failure || (!complete && !rank.received) ? "比较端子标注" : rank.text}</span>
                {rank.textVersion && <small>{rank.textVersion}</small>}
              </div>
              <div title={rank.leadVersion || undefined}>
                <strong>方向模型</strong>
                <span>{failure || (!complete && !rank.received) ? "沿引线比较对端" : rank.lead}</span>
                {rank.leadVersion && <small>{rank.leadVersion}</small>}
              </div>
            </div>
            <div className="flow-local" title={rank.detail}>{local}</div>
          </div>
          <div className="flow-node flow-audit" data-active={active("audit")}>
            <Heading icon={<IconReport />} title="全局接线校验" />
            <span>核对跨页去向、端子配对和分支依据</span>
            <strong>{issueReady ? "已完成校验" : failure ? "未完成" : active("audit") ? "正在校验" : "等待校验"}</strong>
          </div>
          <Connections left={active("render")} right={active("audit")} />
          <div ref={queueNode} className="flow-node flow-queue" data-active={active("render")}>
            <div className="flow-outcome">
              <strong>候选端口{queue && ` · ${queue.total} 项`}</strong>
              {single && queue && <OpenButton row={single} coverage onOpen={onOpen}>
                {queue.pending ? "查看待复核" : "识别覆盖"}
              </OpenButton>}
            </div>
            {queue ? (
              <>
                <dl className="flow-counts">
                  <div><dt>自动核实</dt><dd>{queue.automatic}</dd></div>
                  <div data-pending={queue.pending > 0}><dt>待复核</dt><dd>{queue.pending}</dd></div>
                  <div><dt>人工已处理</dt><dd>{queue.human}</dd></div>
                </dl>
                {queueNotes && <span className="flow-reason">待复核中有 {queueNotes}</span>}
              </>
            ) : <span>{pending}</span>}
          </div>
          <div className="flow-node flow-issues" data-warn={issueReady && flow.issues > 0}>
            <div className="flow-outcome"><strong>接线告警</strong></div>
            {issueReady ? <strong className="flow-number">{flow.issues} 条</strong>
              : <span>{failure ? "结果未完成" : flow.issues ? `已发现 ${flow.issues} 条` : "等待全局校验"}</span>}
            {single && <OpenButton row={single} onOpen={onOpen}>问题清单</OpenButton>}
          </div>
        </div>
        <p className="flow-note">核对全局告警和人工记录后，自动核实只覆盖端口与引线。接线告警单独保留。</p>
        {single && <div className="flow-coverage">校验范围内的文字归类率（含排除项）<strong>{single.coverage}</strong></div>}
        {complete && projects.length > 1 && (
          <div className="flow-projects" aria-label="各项目的识别覆盖与接线告警">
            {projects.map(row => (
              <div key={row.project.run_id} title={row.project.project_id}>
                <span title={row.project.project_name}>{row.project.project_name}</span>
                <span>文字归类率 {row.coverage}</span>
                <OpenButton row={row} coverage onOpen={onOpen}>
                  {row.project.candidate_summary ? `待复核 ${row.project.candidate_summary.pending}` : "识别覆盖"}
                </OpenButton>
                <OpenButton row={row} onOpen={onOpen}>接线告警 {row.project.issue_count}</OpenButton>
              </div>
            ))}
          </div>
        )}
      </div>
    </article>
  )
}

function IconSheets() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d="M8 3h7l4 4v11a1 1 0 0 1-1 1H8a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z" />
      <path d="M4 7v12a1 1 0 0 0 1 1h9" />
      <path d="M11 11h5M11 14h5M11 17h3" />
    </svg>
  )
}

function IconChip() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <rect x="7" y="7" width="10" height="10" rx="2" />
      <rect x="10" y="10" width="4" height="4" rx="0.5" />
      <path d="M10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4" />
    </svg>
  )
}

function IconMerge() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <circle cx="6" cy="5" r="2" />
      <circle cx="6" cy="19" r="2" />
      <circle cx="18" cy="12" r="2" />
      <path d="M6 7v10" />
      <path d="M8 6c5 0 8 2 8 5" />
      <path d="M8 18c5 0 8-2 8-5" />
    </svg>
  )
}

function IconReport() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <rect x="5" y="4" width="14" height="17" rx="2" />
      <path d="M9 4h6v3H9z" />
      <path d="m9 13 2 2 4-4" />
    </svg>
  )
}

function IconNetwork() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true">
      <path d="m5 6 5-2m-5 2 5 6m-5 6 5-6m-5 6 5 2m4-16 5 7m-5 1h5m-5 8 5-7" />
      <circle cx="4" cy="6" r="1.8" /><circle cx="4" cy="18" r="1.8" />
      <circle cx="12" cy="4" r="1.8" /><circle cx="12" cy="12" r="1.8" /><circle cx="12" cy="20" r="1.8" />
      <circle cx="20" cy="12" r="1.8" />
    </svg>
  )
}
