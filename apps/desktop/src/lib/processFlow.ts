import type { CandidateSummary, RecentProject, SidecarEvent } from "../types"
import { networkOutcome, summarizeRanking, updateRanking, type RankingFlow } from "./terminalRanker.ts"

const stages = [
  ["scan", "扫描图纸", "查找项目与图纸"],
  ["convert", "读取图纸", "转换或复用图纸"],
  ["extract", "图元识别", "提取文字、图块、导线"],
  ["pair", "端子配对", "核对针脚和对端号码"],
  ["rank", "疑难接线", "仅对规则未解决的引线推理"],
  ["audit", "全局校验", "检查跨页去向与分支"],
  ["render", "端口分流", "结合告警与人工记录"],
] as const

type Stage = (typeof stages)[number][0]
type InputStats = {
  sheets?: number
  conversions?: Record<string, number>
  reused?: number
  texts?: number
  lines?: number
  pairs?: number
}

export type ProcessFlow = {
  root: string
  currentRoot: string
  expected: number
  stage: Stage
  inputs: Record<string, InputStats>
  page?: { id: string; name: string; order?: number }
  ranking: RankingFlow
  audited: string[]
  projects: RecentProject[]
  issues: number
  finished: boolean
}

export function initialFlow(root = ""): ProcessFlow {
  return { root, currentRoot: root, expected: 0, inputs: {}, stage: "scan", ranking: {}, audited: [],
    projects: [], issues: 0, finished: false }
}

function updateInput(flow: ProcessFlow, stage: Stage, stats: InputStats, root = flow.currentRoot): ProcessFlow {
  return { ...flow, stage, page: undefined,
    inputs: { ...flow.inputs, [root]: { ...flow.inputs[root], ...stats } } }
}

/** Analysis visits each project before the batch starts global checks. Progress
 * reports finish a stage. They are not a per-sheet trace through V1 or V2. */
export function advanceFlow(flow: ProcessFlow, event: SidecarEvent): ProcessFlow {
  if (event.event === "run_started") return initialFlow(event.input_root)
  if (flow.finished) return flow
  switch (event.event) {
    case "project_started":
      return { ...flow, currentRoot: event.project_root, expected: event.project_count ?? flow.expected,
        inputs: { ...flow.inputs, [event.project_root]: {} },
        stage: "scan", page: undefined }
    case "progress": {
      const root = event.project_root ?? flow.currentRoot
      switch (event.stage) {
        case "scan": return updateInput(flow, "convert", { sheets: event.sheet_count }, root)
        case "convert": return event.conversion_counts
          ? updateInput(flow, "extract", { conversions: event.conversion_counts }, root) : flow
        case "extract": return updateInput(flow, "pair", {
          texts: event.text_count, lines: event.line_count, reused: event.reused_page_count,
        }, root)
        case "pair": return updateInput(flow, "rank", { pairs: event.pair_count }, root)
        case "audit": return { ...flow, stage: "audit" }
        default: return flow
      }
    }
    case "page_started":
      return event.stage === "convert" ? { ...flow, stage: "convert",
        page: { id: event.file_id, name: event.filename, order: event.sheet_order } } : flow
    case "page_finished": {
      if (event.stage !== "convert") return flow
      const counts = flow.inputs[flow.currentRoot]?.conversions ?? {}
      const next = updateInput(flow, "convert", { conversions: {
        ...counts, [event.status]: (counts[event.status] ?? 0) + 1,
      } })
      return flow.page?.id === event.file_id ? next : { ...next, page: flow.page }
    }
    case "ranker_started":
    case "ranker_finished":
      return { ...flow, stage: "rank", ranking: updateRanking(flow.ranking, event) }
    case "project_artifacts_ready":
      return { ...flow, stage: "audit" }
    case "issue_found":
      return { ...flow, stage: "audit", issues: flow.issues + 1 }
    case "audit_finished": {
      const audited = [...new Set([...flow.audited, event.project_dir])]
      return { ...flow, audited, stage: audited.length >= (flow.expected || Object.keys(flow.inputs).length)
        ? "render" : "audit" }
    }
    case "project_stored":
      return { ...flow, stage: "render" }
    case "run_finished":
      return finishFlow(flow, event.projects)
    default: return flow
  }
}

export function finishFlow(flow: ProcessFlow, projects: RecentProject[]): ProcessFlow {
  return { ...flow, stage: "render", finished: true, page: undefined, projects,
    issues: projects.reduce((n, p) => n + p.issue_count, 0) }
}

export function refreshQueue(flow: ProcessFlow, runId: string, summary: CandidateSummary): ProcessFlow {
  if (!flow.projects.some(project => project.run_id === runId)) return flow
  return { ...flow, projects: flow.projects.map(project =>
    project.run_id === runId ? { ...project, candidate_summary: summary } : project) }
}

// A partial batch is not a zero backlog. A project without inventory stays
// unknown, even when we have a local model result for that project.
export function combinedQueue(projects: RecentProject[]) {
  if (!projects.length) return null
  const result = { total: 0, automatic: 0, pending: 0, problems: 0, diagnostic: 0, excluded: 0, human: 0, auditConflicts: 0, humanConflicts: 0 }
  for (const { candidate_summary: s } of projects) {
    if (!s) return null
    const counts = [s.automatic, s.pending, s.human, s.diagnostic ?? 0, s.attached ?? 0, s.excluded ?? 0]
    if (![s.total, s.problems ?? s.pending, ...counts].every(n => Number.isSafeInteger(n) && n >= 0)
        || counts.reduce((sum, n) => sum + n, 0) !== s.total || (s.problems ?? 0) > s.pending) return null
    result.problems += s.problems ?? s.pending
    result.diagnostic += s.diagnostic ?? 0
    result.excluded += s.excluded ?? 0
    result.total += s.total
    result.automatic += s.automatic
    result.pending += s.pending
    result.human += s.human
    result.auditConflicts += s.attached ?? s.reasons?.audit_conflict ?? 0
    result.humanConflicts += s.reasons?.human_conflict ?? 0
  }
  return result
}

export function describeFlow(flow: ProcessFlow, analyzing: boolean, failure: string | null) {
  const complete = !failure && flow.finished
  const running = analyzing && !failure && !complete
  const inputs = Object.values(flow.inputs)
  const expected = complete ? flow.projects.length : flow.expected || inputs.length
  const rank = summarizeRanking(flow.ranking, running, complete, expected)
  const queue = complete ? combinedQueue(flow.projects) : null
  if (queue) rank.local = networkOutcome(flow.projects.map(p => p.candidate_summary?.network)) ?? rank.local
  const sheets = complete ? flow.projects.reduce((n, p) => n + p.sheet_count, 0)
    : inputs.reduce((n, p) => n + (p.sheets ?? 0), 0)
  const pairs = complete ? flow.projects.reduce((n, p) => n + p.pair_count, 0)
    : inputs.some(p => p.pairs != null) ? inputs.reduce((n, p) => n + (p.pairs ?? 0), 0) : null
  const texts = inputs.reduce((n, p) => n + (p.texts ?? 0), 0)
  const lines = inputs.reduce((n, p) => n + (p.lines ?? 0), 0)
  const reused = inputs.reduce((n, p) => n + (p.reused ?? 0), 0)
  const conversions = inputs.flatMap(p => Object.entries(p.conversions ?? {}))
  const counted = (key: string) => conversions.reduce((n, [status, count]) => n + (status === key ? count : 0), 0)
  const converted = counted("converted"), cached = counted("cached"), skipped = counted("skipped")
  const processed = conversions.reduce((n, [, count]) => n + count, 0)
  const failed = processed - converted - cached - skipped
  const step = stages.findIndex(([id]) => id === flow.stage)
  const auditDone = !failure && (complete || !!expected && flow.audited.length >= expected)
  const details: Partial<Record<Stage, string>> = {
    scan: complete || inputs.some(p => p.sheets != null) ? `${complete ? expected : inputs.length} 个项目 · ${sheets} 张图纸` : undefined,
    convert: conversions.length ? [`转换 ${converted}`, cached && `复用 ${cached}`, skipped && `跳过 ${skipped}`,
      failed && `失败 ${failed}`].filter(Boolean).join(" · ") : undefined,
    extract: inputs.some(p => p.texts != null) ? `文字 ${texts} · 线段 ${lines}${reused ? ` · 复用 ${reused} 页图元` : ""}` : undefined,
    pair: pairs != null ? `识别配对 ${pairs} 组` : undefined,
    rank: failure ? "未完成核对" : rank.active ? "正在本机核对" : rank.received || complete ? rank.local : undefined,
    audit: failure ? "未完成校验" : auditDone ? `接线告警 ${flow.issues} 条`
      : flow.audited.length ? `已校验 ${flow.audited.length} 个项目` : undefined,
    render: failure ? "未生成分流结果" : queue ? queue.total ? `需要判断 ${queue.problems} 个问题 · 诊断 ${queue.diagnostic} 项` : "无候选端口"
      : complete ? "未提供候选统计" : undefined,
  }
  const cards = stages.map(([id, label, hint], index) => ({
    id, label, active: running && id === flow.stage, detail: details[id] ?? hint,
    warning: (id === "convert" && failed > 0) || (id === "rank" && complete && rank.partial)
      || (id === "render" && complete && !queue) || (!!failure && flow.stage === id),
    done: (!failure || index < 2) && (complete || index < step)
      && (id === "rank" ? rank.finished : id === "render" ? !!queue : !!details[id]),
  }))
  // One unit per observed project stage. Keep the last step open until
  // run_finished, including when all candidates have local support.
  const finishedProjects = Math.max(0, inputs.length - 1)
  const units = step < 5 ? 5 * finishedProjects + step : 5 * expected + flow.audited.length
  const progress = complete ? 100 : Math.min(99, Math.floor(100 * units / (6 * Math.max(1, expected) + 1)))
  return { running, complete, failure, cards, progress, expected, sheets, processed, failed, cached,
    pairs, rank, queue, auditDone, stage: flow.stage, stageLabel: stages[step][1], issues: flow.issues,
    page: flow.page, projects: flow.projects, currentRoot: flow.currentRoot, root: flow.root }
}

export type FlowDisplay = ReturnType<typeof describeFlow>
