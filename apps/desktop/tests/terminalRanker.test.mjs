import { test } from "node:test"
import assert from "node:assert/strict"
import { rankingSubject, summarizeRanking, updateRanking } from "../src/lib/terminalRanker.ts"
import { coverageFilter, initialCoverageQuery, itemName } from "../src/lib/coverage.ts"

const summary = { version: "M", status: "complete", ranked: 600, different: 1,
  missing_target: 2, elapsed_ms: 63.3, audit_eligible: false }
const finish = (flow, project_id, result = summary) =>
  updateRanking(flow, { event: "ranker_finished", project_id, summary: result })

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
  assert.equal(summarizeRanking(flow, false, false).state, "排序中断")
  assert.equal(summarizeRanking(flow, false, false).finished, false)
})

test("real model events replace duplicate project summaries and account for misses and unavailable runs", () => {
  const a = finish({}, "one")
  const both = finish(finish(a, "one"), "two")
  const actual = summarizeRanking(both, false, true)
  assert.equal(actual.state, "已排序 1200 组")
  assert.equal(actual.detail, "分歧 2 · 未定位 4 · 127 ms")
  assert.equal(actual.versions, "M")
  assert.equal(summarizeRanking(a, false, true).state, "已排序 600 组")
  const skipped = finish(both, "one", { status: "unavailable", ranked: 0, different: 0, elapsed_ms: 0 })
  assert.equal(summarizeRanking(skipped, false, true).state, "部分完成")
  assert.equal(summarizeRanking(skipped, false, true).finished, false)
  assert.equal(summarizeRanking(finish({}, "one", { ...summary, ranked: 0, status: "no_candidates" }), false, true).state, "无可排序组")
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
