import assert from "node:assert/strict"
import { test } from "node:test"
import { checkCoverageTarget, coverageFilter, decisionPayload, initialCoverageQuery, itemName, machineItemLabel, leadGuidance, reviewQuestion, contactVersion, recognitionNotes } from "../src/lib/coverage.ts"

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

const a = { port_id: "A", insert_handle: "11", local_number: "2", identity: "Q1", point: [5, 9] }
const b = { ...a, port_id: "B", insert_handle: "22", identity: "Q2" }

function leadItem(comparison, terminals, declared, reason = "foreign_branch") {
  return {
    kind: "port",
    pin_binding: { local_number: "1", peer: a },
    candidate_decision: { version: contactVersion, status: "review", reason, lead: { suggestion: "WRONG" } },
    lead_trace: {
      comparison,
      geometry: { status: "complete", terminals, wire_handles: ["W"] },
      cad: { terminals: declared, wire_handles: ["W"] },
    },
  }
}

test("agreed multi-terminal walks list every port and never pick one from the model", () => {
  const item = leadItem("agree", [a, b], [a, b])
  const [row] = leadGuidance(item)
  assert.equal(row.label, "图面与原生记录一致")
  assert.match(row.text, /Q1.*Q2/)
  assert.match(reviewQuestion(item), /多个端子/)
  assert.doesNotMatch(itemName(item), /→/)
})

test("conflicts show two sets without a single recommended target", () => {
  const item = leadItem("conflict", [a], [a, b])
  const rows = leadGuidance(item)
  assert.deepEqual(rows.map(r => r.label), ["图面走线", "原生记录"])
  assert.doesNotMatch(rows[0].text, /Q2|WRONG/)
  assert.match(rows[1].text, /Q1.*Q2/)
  assert.match(reviewQuestion(item), /去向冲突/)
  assert.doesNotMatch(itemName(item), /→/)
})

test("drawn pins without a number show their location and a focused question", () => {
  const pin = { ...a, identity: null }
  const item = leadItem("geometry", [], [], "missing_peer_number")
  item.lead_trace.geometry.direct_pin = pin
  const [row] = leadGuidance(item)
  assert.equal(row.label, "仅图面走线")
  assert.match(row.text, /图块 11.*5, 9/)
  assert.match(reviewQuestion(item), /编号/)
  for (const reason of ["source_contact_unproven", "own_marker_unproven"]) {
    assert.equal(reviewQuestion(leadItem("agree", [a], [a], reason)), "本端是哪个针脚？")
  }
  assert.equal(leadGuidance(leadItem("geometry", [a], []))[0].label, "仅图面走线")
})

test("model suggestions require an unanswered single segment in a current run", () => {
  const item = leadItem(undefined, [], [], "missing_record")
  assert.deepEqual(leadGuidance(item), [{ label: "模型建议，未经记录验证", text: "WRONG" }])
  item.candidate_decision.status = "automatic"
  assert.deepEqual(leadGuidance(item), [])
  item.candidate_decision.status = "review"
  item.lead_trace.cad.wire_handles.push("B")
  assert.deepEqual(leadGuidance(item), [])
  item.lead_trace.cad.wire_handles.pop()
  item.lead_trace.geometry.wire_handles.push("B")
  assert.deepEqual(leadGuidance(item), [])
  item.lead_trace.geometry.wire_handles.pop()
  item.candidate_decision.version = "physical-contact-v2"
  assert.deepEqual(leadGuidance(item), [])
})

test("recognition results are described plainly and never as errors", () => {
  const relation = (kind, id = "R1") => ({ id, kind, class: "audit_only" })
  const rec = status => ({ kind: "native_block_pin", peer: "1n707", status })
  assert.deepEqual(recognitionNotes({ relations: [relation("native_block_pin")], recognition: rec("corroborated") }),
    ["对端 1n707，已由其他图页印证"])
  assert.deepEqual(recognitionNotes({ relations: [], recognition: rec("uncorroborated") }),
    ["图上读出对端 1n707，尚无其他图页印证"])
  assert.deepEqual(recognitionNotes({ recognition: rec("other_partner") }),
    ["图上读出对端 1n707，其他图页记录不同"])
  assert.deepEqual(recognitionNotes({ relations: [relation("device_internal")] }), ["同一装置内部连接，不计入覆盖率"])
  assert.deepEqual(recognitionNotes({ relations: [relation("no_external_connection")] }), ["未接外部线路"])
})

test("pair proofs and unnamed equipment are described", () => {
  const notes = (kind, peer) => recognitionNotes({ relations: [{ id: "R1", kind, class: "audit_only", peer }] })
  assert.deepEqual(notes("paired_on_sheet", "1ID7"), ["对端 1ID7，本图已有通过的配对"])
  assert.deepEqual(notes("confirmed_elsewhere", "1ID7"), ["对端 1ID7，已由其他图页印证"])
  assert.deepEqual(notes("drawn_pair", "1ID7"), ["对端 1ID7，图上连线与已有配对一致"])
  assert.deepEqual(notes("unnamed_equipment"), ["连接的元件没有编号，不审计"])
})

test("earlier coverage records gain no recognition wording", () => {
  assert.deepEqual(recognitionNotes({}), [])
  assert.deepEqual(recognitionNotes({ relations: [
    { id: "PSW1", kind: "wire_component_mapping", class: "project_relation" },
    { id: "XDI:d3b8", kind: "device_internal", class: "audit_only" },
  ] }), [])
})
