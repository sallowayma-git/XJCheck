import assert from "node:assert/strict"
import { test } from "node:test"
import { advanceFlow, combinedQueue, describeFlow, finishFlow, initialFlow, refreshQueue } from "../src/lib/processFlow.ts"

const apply = (...events) => events.reduce(advanceFlow, initialFlow("input"))
const start = (project_root, project_count = 1) => ({ event: "project_started", project_root, project_count })
const progress = (stage, data) => ({ event: "progress", stage, ...data })
const local = { version: "TLR", ranked: 212, elapsed_ms: 42, status: "complete", different: 1,
  lead_checks: { lead_version: "TLP", candidates: 72, ranked: 49, supported: 44 } }
const ranked = (project_id, summary = local) => ({ event: "ranker_finished", project_id, summary })
const a = { project_id: "a", run_id: "s:a", project_name: "panel", issue_count: 1, diagnostic_count: 220,
  pair_count: 800, sheet_count: 5,
  candidate_summary: { total: 72, automatic: 43, pending: 29, human: 0, reasons: { audit_conflict: 1 } } }
const b = { ...a, run_id: "s:b", project_id: "b", issue_count: 53, pair_count: 102,
  candidate_summary: { total: 6, automatic: 1, pending: 3, human: 2 } }
const finish = (...projects) => ({ event: "run_finished", projects, project_count: projects.length })

test("local support, ranked comparisons, and the committed queue remain separate", () => {
  const partial = apply(start("a"), ranked("a"), { event: "project_artifacts_ready", project_dir: "a" })
  const interim = describeFlow(partial, true, null)
  assert.equal(interim.queue, null)
  assert.equal(interim.rank.text, "已排序 212 组")
  assert.equal(interim.rank.lead, "已比较 49 项")
  assert.equal(interim.rank.local, "局部吻合 44 / 72 项")
  assert.ok(!interim.auditDone && !interim.complete && interim.progress < 100)
  const checking = advanceFlow(partial, { event: "audit_finished", project_dir: "a", issue_count: 1 })
  assert.equal(describeFlow(checking, true, null).queue, null)
  const committed = describeFlow(advanceFlow(checking, finish(a)), false, null)
  assert.equal(committed.issues, 1)
  assert.equal(committed.queue.automatic, 43)
  assert.equal(committed.queue.auditConflicts, 1)
  assert.equal(committed.queue.pending, 29)
  assert.equal(committed.progress, 100)
})

test("multiple projects with the same name accumulate by root and run, including all warnings beyond the live list", () => {
  const events = [start("a/panel", 2), progress("scan", { sheet_count: 5 }),
    progress("convert", { conversion_counts: { converted: 5 } }),
    progress("extract", { text_count: 3, line_count: 4 }), progress("pair", { pair_count: 800 }), ranked("a"),
    start("b/panel", 2), progress("scan", { sheet_count: 5 }),
    progress("convert", { conversion_counts: { cached: 4, skipped: 1 } }),
    progress("extract", { text_count: 10, line_count: 2 }), progress("pair", { pair_count: 102 }),
    ranked("b", { ...local, lead_checks: { candidates: 6, supported: 1, ranked: 2, lead_version: "TLP" } }),
    { event: "project_artifacts_ready", project_dir: "a" },
    { event: "audit_finished", project_dir: "a", issue_count: 1 },
    { event: "project_artifacts_ready", project_dir: "b" },
    { event: "audit_finished", project_dir: "b", issue_count: 53 }, finish(a, b)]
  let flow = initialFlow()
  let last = 0
  for (const e of events) {
    flow = advanceFlow(flow, e)
    const value = describeFlow(flow, true, null)
    assert.ok(value.progress >= last, JSON.stringify(e))
    last = value.progress
    if (e.event !== "run_finished") assert.equal(value.queue, null)
  }
  const view = describeFlow(flow, false, null)
  assert.deepEqual([view.sheets, view.processed, view.cached, view.failed, view.pairs, view.issues], [10, 10, 4, 0, 902, 54])
  assert.equal(view.rank.local, "局部吻合 45 / 78 项")
  assert.deepEqual(view.queue, { total: 78, automatic: 44, pending: 32, human: 2, auditConflicts: 1, humanConflicts: 0 })
  assert.equal(advanceFlow(flow, ranked("a")), flow)
})

test("human decisions and undo update only the matching completed run", () => {
  const before = apply(finish(a, b))
  const saved = { ...b.candidate_summary, automatic: 0, pending: 4, reasons: { human_conflict: 1 } }
  const changed = refreshQueue(before, b.run_id, saved)
  assert.equal(refreshQueue(before, "old:b", saved), before)
  assert.equal(changed.projects[0], a)
  assert.equal(combinedQueue(changed.projects).humanConflicts, 1)
  assert.equal(combinedQueue(changed.projects).pending, 33)
  assert.deepEqual(refreshQueue(changed, b.run_id, b.candidate_summary), before)
  const fresh = advanceFlow(changed, { event: "run_started", input_root: "new" })
  assert.deepEqual(fresh, initialFlow("new"))
})

test("a committed, empty inventory differs from unavailable, inconsistent, and legacy inventory", () => {
  const none = { ...a, candidate_summary: { total: 0, pending: 0, automatic: 0, human: 0 } }
  const view = describeFlow(finishFlow(initialFlow(), [none]), false, null)
  assert.equal(view.queue.total, 0)
  assert.equal(view.issues, 1)
  assert.equal(view.rank.local, "未收到结果")
  assert.equal(view.cards.find(s => s.id === "rank").done, false)
  assert.equal(combinedQueue([]), null)
  for (const candidate_summary of [undefined, { ...a.candidate_summary, total: 1 }, { total: 2, automatic: 3, pending: -1, human: 0 }]) {
    const unknown = describeFlow(apply(ranked("a"), finish(a, { ...b, candidate_summary })), false, null)
    assert.equal(unknown.queue, null)
    assert.equal(unknown.rank.partial, true)
    assert.equal(unknown.cards.at(-1).done, false)
  }
})

test("cached pages bypassing progress events and skipped files are reconciled once", () => {
  const initial = apply(start("a"), progress("scan", { sheet_count: 5 }),
    { event: "page_started", stage: "convert", file_id: "x", filename: "one.dwg" },
    { event: "page_finished", stage: "convert", file_id: "x", status: "converted" })
  assert.equal(describeFlow(initial, true, null).processed, 1)
  const actual = progress("convert", { conversion_counts: { converted: 1, cached: 2, skipped: 1, failed_invalid_header: 1 } })
  const ended = advanceFlow(advanceFlow(initial, actual), actual)
  const view = describeFlow(ended, true, null)
  assert.deepEqual([view.sheets, view.processed, view.failed, view.cached, view.stage], [5, 5, 1, 2, "extract"])
  assert.equal(view.cards[1].warning, true)
  const extracted = describeFlow(advanceFlow(ended, progress("extract", {
    text_count: 320, line_count: 15, reused_page_count: 3,
  })), true, null)
  assert.equal(extracted.processed, 5)
  assert.equal(extracted.cached, 2)
  assert.match(extracted.cards[2].detail, /复用 3 页图元/)
})

test("interrupted, incomplete, and missing model results never announce a clean queue", () => {
  const interrupted = apply(start("a"), { event: "ranker_started", project_id: "a" })
  const broken = describeFlow(interrupted, false, "校验失败")
  assert.equal(broken.rank.local, "核对中断")
  assert.ok(!broken.complete && !broken.running && !broken.queue)
  const failed = describeFlow(advanceFlow(interrupted, finish(a)), false, "分析未完成")
  assert.ok(!failed.complete && !failed.auditDone && !failed.queue && failed.progress < 100)
  assert.equal(failed.cards.slice(2).some(c => c.done), false)
  assert.equal(failed.cards.at(-1).detail, "未生成分流结果")
})

test("a single peer does not require lead scoring, and expert outages are independent", () => {
  const view = (lead_checks, status = "complete") =>
    describeFlow(apply(ranked("a", { ...local, status, lead_checks }), finish(a)), false, null).rank
  const only = { lead_version: null, candidates: 1, ranked: 0, supported: 1 }
  assert.equal(view(only).lead, "无多选比较")
  assert.equal(view(only).partial, false)
  const absent = view({ ...only, supported: 0, reasons: { lead_unavailable: 1 } })
  assert.match(absent.lead, /模型不可用/)
  assert.equal(absent.text, "已排序 212 组")
  assert.equal(absent.finished, false)
  assert.equal(view(local.lead_checks, "unavailable").text, "模型不可用")
  assert.equal(view(local.lead_checks, "unavailable").lead, "已比较 49 项")
  assert.equal(view({ candidates: 10, supported: 6 }).lead, "未提供次数")
  assert.equal(view({ candidates: 0, supported: 0 }).lead, "无候选端口")
})
