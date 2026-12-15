import assert from "node:assert/strict"
import { test } from "node:test"
import { checkCoverageTarget, coverageFilter, decisionPayload, initialCoverageQuery, itemName, machineItemLabel } from "../src/lib/coverage.ts"

test("overlapping missing-record views retain the agreement category and use the snapshot flags", () => {
  const hint = { category: "agreed", unanimous_without_records: false, unassigned_number: false }
  assert.equal(machineItemLabel(hint), "预标一致")
  assert.equal(machineItemLabel({ ...hint, unanimous_without_records: true }), "直连未见记录")
  assert.equal(machineItemLabel({ ...hint, unanimous_without_records: true, unassigned_number: true }), "直连未见记录 · 快照缺本端号")
  for (const decisionFilter of ["machine_unanimous_without_records", "machine_unassigned_number"]) {
    assert.deepEqual(coverageFilter(initialCoverageQuery, { decisionFilter }), {
      ...initialCoverageQuery, decisionFilter, kind: "port", statusFilter: "candidate",
    })
  }
})

test("machine queues select candidates and clear on incompatible filters", () => {
  const query = { ...initialCoverageQuery, kind: "wire", offset: 50, sheetId: "S1" }
  const queue = coverageFilter(query, { decisionFilter: "machine_conflict" })
  assert.deepEqual(queue, {
    ...initialCoverageQuery, kind: "port", statusFilter: "candidate", decisionFilter: "machine_conflict", sheetId: "S1",
  })
  assert.equal(coverageFilter(queue, { offset: 50 }).decisionFilter, "machine_conflict")
  assert.equal(coverageFilter(queue, { kind: "wire", statusFilter: "" }).decisionFilter, "")
  assert.equal(coverageFilter(queue, { statusFilter: "project_relation" }).decisionFilter, "")
  assert.deepEqual(coverageFilter(queue, initialCoverageQuery), initialCoverageQuery)
})

test("coverage responses belong to the selected project, run and object", () => {
  const run = { projectId: "project", runId: "run" }
  const payload = { project_id: "project", run_id: "run", item: { item_id: "port-1" } }
  assert.equal(checkCoverageTarget(run, payload, "port-1"), payload)
  assert.throws(() => checkCoverageTarget(run, payload, "port-2"))
  assert.throws(() => checkCoverageTarget(run, { ...payload, run_id: "new-run" }))
  assert.throws(() => checkCoverageTarget(run, { ...payload, project_id: "copy" }))
})

test("confirming the object alone never confirms its contact", () => {
  assert.deepEqual(decisionPayload({ action: "confirm" }), {
    action: "confirm", contact: null, alternativeId: null, note: null,
  })
  assert.equal(decisionPayload({ action: "confirm", contact: "rejected" }).contact, "rejected")
})

test("only corrections carry the chosen alternative and withdrawal drops all draft values", () => {
  const draft = { contact: "confirmed", alternative_id: "wire-1", note: "  一次接线  " }
  assert.deepEqual(decisionPayload({ action: "correct", ...draft }), {
    action: "correct", contact: "confirmed", alternativeId: "wire-1", note: "一次接线",
  })
  for (const action of ["uncertain", "duplicate", "reject"]) {
    assert.deepEqual(decisionPayload({ action, ...draft }), {
      action, contact: null, alternativeId: null, note: "一次接线",
    })
  }
  assert.deepEqual(decisionPayload({ action: "undo", ...draft }), { action: "undo" })
})

test("candidate labels use drawing identifiers instead of internal discovery hashes", () => {
  assert.equal(itemName({
    kind: "port", insert_handle: "23A", marker_handle: "discovered:0001",
    native_evidence: { port_number: "1", terminal_handle: "E3" },
  }), "端口 1 · 图块 23A · 标记 E3")
  assert.equal(itemName({ kind: "wire", handle: "28" }), "线段 28")
})

test("physical slots and peer numbers never form the engineering name of an anonymous contact", () => {
  const pin = { local_number: "2", device: { value: "Q5" }, peer: { identity: "Q5-104" } }
  const item = { kind: "port", insert_handle: "B7", pin_binding: pin }
  assert.equal(itemName(item), "本地针脚 2 → Q5-104 · 图块 B7")
  pin.component = { identity: "K1-8" }
  assert.equal(itemName(item), "K1-8 → Q5-104 · 图块 B7")
  pin.peer = { insert_handle: "C5", local_number: "3" }
  assert.equal(itemName(item), "K1-8 → 图块 C5 针脚 3 · 图块 B7")
})
