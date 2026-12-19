import { test } from "node:test"
import assert from "node:assert/strict"
import { networkOutcome, rankingSubject, summarizeRanking, updateRanking } from "../src/lib/terminalRanker.ts"
import { candidateViews, coverageFilter, defaultReviewQuery, initialCoverageQuery, itemName } from "../src/lib/coverage.ts"

const summary = { version: "M", status: "complete", ranked: 600, different: 1,
  missing_target: 2, elapsed_ms: 63.3, audit_eligible: false }
const finish = (flow, project_id, result = summary) =>
  updateRanking(flow, { event: "ranker_finished", project_id, summary: result })

test("the review opens on real exceptions and leaves other observations accessible", () => {
  assert.equal(defaultReviewQuery.decisionFilter, "candidate_pending")
  assert.equal(defaultReviewQuery.statusFilter, "candidate")
  for (const key of Object.keys(candidateViews)) {
    const decisionFilter = "candidate_" + key
    const q = coverageFilter({ ...initialCoverageQuery, offset: 50, kind: "wire" }, { decisionFilter })
    assert.equal(q.kind, "port")
    assert.equal(q.statusFilter, "candidate")
    assert.equal(q.offset, 0)
    assert.equal(coverageFilter(q, { offset: 50 }).decisionFilter, decisionFilter)
    assert.equal(coverageFilter(q, { kind: "wire" }).decisionFilter, "")
    assert.equal(coverageFilter(q, { statusFilter: "project_relation" }).decisionFilter, "")
    assert.deepEqual(coverageFilter(q, initialCoverageQuery), initialCoverageQuery)
  }
})

test("lead check progress never converts local support into a project audit conclusion", () => {
  const both = finish({}, "one", { ...summary, lead_checks: { candidates: 62, supported: 54, lead_version: "TLP" } })
  const flow = summarizeRanking(both, false, true)
  assert.equal(flow.state, "统计不完整")
  assert.equal(networkOutcome([undefined]), undefined)
})

test("a verified path displays the peer but never invents a local equipment number", () => {
  const item = { kind: "port", pin_binding: { local_number: "2" }, insert_handle: "A",
    lead_trace: { status: "verified", peer: { identity: "1n431" } } }
  assert.equal(itemName(item), "本地针脚 2 → 1n431 · 图块 A")
})

test("a peer display or local pin is never presented as the current terminal", () => {
  assert.equal(rankingSubject({ subject: "terminal", symbol_display: true }), "图块标注")
  assert.equal(rankingSubject({ subject: "peer", symbol_display: true }), "直连对端图块标注")
  assert.equal(rankingSubject({ subject: "peer", local_pin: true }), "直连对端局部针号")
  assert.equal(rankingSubject({ subject: "peer" }), "直连对端标注")
})

test("the advisory node never counts a completed audit as a completed network run", () => {
  assert.equal(summarizeRanking({}, false, false).state, "等待候选")
  assert.equal(summarizeRanking({}, false, true).state, "未收到结果")
  const flow = updateRanking({}, { event: "ranker_started", project_id: "one" })
  assert.equal(summarizeRanking(flow, true, false).active, true)
  assert.equal(summarizeRanking(flow, false, false).state, "核对中断")
  assert.equal(summarizeRanking(flow, false, false).finished, false)
})

test("network counts replace duplicates and never use text ranking totals", () => {
  const result = { ...summary, lead_checks: { ranked: 7 } }
  const flow = finish(finish(finish({}, "one", result), "one", result), "two", result)
  assert.equal(summarizeRanking(flow, false, true).state, "网络介入 14 项")
  const network = { intervened: 7, solved: 2, manual: 5 }
  assert.equal(networkOutcome([network, network]), "网络介入 14 项 · 解决 4 项 · 留给人工 10 项")
  assert.equal(networkOutcome([network, { ...network, solved: 0 }]), undefined)
})

test("contact role and neural comparison filters select the right kind without retaining stale status", () => {
  const switches = coverageFilter({ ...initialCoverageQuery, kind: "wire", offset: 50 }, { decisionFilter: "contact_role" })
  assert.equal(switches.kind, "port")
  assert.equal(switches.statusFilter, "candidate")
  const differences = coverageFilter(switches, { decisionFilter: "ranker_difference" })
  assert.equal(differences.kind, "port")
  assert.equal(differences.statusFilter, "")
  assert.equal(coverageFilter(differences, { kind: "wire" }).decisionFilter, "")
  for (const decisionFilter of ["ranker_multi_lead", "ranker_local_pin", "ranker_symbol_display", "ranker_view_changed",
    "ranker_no_reference", "ranker_tied"]) {
    const ranked = coverageFilter(switches, { decisionFilter })
    assert.equal(ranked.kind, "port")
    assert.equal(ranked.statusFilter, "")
    assert.equal(coverageFilter(ranked, { kind: "wire" }).decisionFilter, "")
  }
  assert.equal(coverageFilter(switches, { statusFilter: "local_only" }).decisionFilter, "")
})

test("suggested labels and contact ordinals cannot replace the peer or create a new engineering number", () => {
  const row = { kind: "port", insert_handle: "B", pin_binding: { local_number: "4", peer: { identity: "2n504" },
    contact_role: { role: "fixed_contact" } }, label_ranking: { top: "2n505" } }
  assert.equal(itemName(row), "固定触点 → 2n504 · 图块 B")
  row.pin_binding.contact_role.role = "blade_hinge"
  assert.equal(itemName(row), "刀片转轴 → 2n504 · 图块 B")
})
