"""A supported physical assignment may leave the queue only after audit."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from dwg_audit import candidate_decision as decision
from dwg_audit import terminal_lead_ranker as lead
from dwg_audit.audit.lead_evidence import (
    LeadEvidence, _consistent_pairs, _matches_local_reference, _overlaps_edge, trace_candidates,
)
from dwg_audit.prelabel_schema import observed_item, physical_sample_hash


def _item():
    peer = dict(insert_handle="remote", point=[10, 0], port_id="p1", category="端子",
                identity="1QD1", label_handle="label")
    return dict(in_audit_scope=True, electrical_union_eligible=False, file_id="F", sheet_id="S",
                kind="port", port_id="A1", insert_handle="A", coverage_status="candidate",
                pin_binding=dict(local_number="2", insert_handle="A", point=[0, 0]),
                native_evidence=dict(pairs=[dict(id="P", status="review")]),
                lead_trace=dict(status="verified", scope="internal_lead", departure=[0, 0], arrival_side=1, peer=peer,
                    wire_handles=["W"], path=[dict(handle="W", segment=[0, 0, 10, 0])],
                    electrical_union_eligible=False),
                label_ranking=dict(status="verified_reference", subject="peer", native_handle="label",
                                   native="1QD1", distance=2, height=1))


def _offset():
    item = _item()
    trace = item["lead_trace"]
    trace["peer"]["point"] = [10, .01]
    trace.update(status="offset", record_id="R", source_handle="H",
                 gap=dict(unique=True, declared_id="p1", marker_length=1, distance=.01,
                          marker=[10, .01], endpoint=[10, 0], registered="1QD1", wire_handle="W"))
    return item


def _supported():
    item = _item()
    field = lead.Field(("p1", "p2"), ((1,), (-1,)))
    model = dict(hidden=[[1]], bias=[0], out=[4], version="test")
    layout = SimpleNamespace(field=lambda *args: field)
    item["candidate_decision"] = decision.assess(item, layout, model)
    assert item["candidate_decision"]["status"] == "supported"
    return item


def _run(**meta):
    return dict(metadata={**dict(include_audit=True, clean_conclusion_allowed=True, analysis_status="COMPLETE"), **meta},
                status="completed", issue_count=0)


def test_local_corroboration_never_writes_an_electrical_or_training_claim():
    item = _supported()
    result = decision.finalize(item, _run(), [], "source")
    assert result["status"] == "automatic" and result["scope"] == "internal_lead"
    assert not (result["training_eligible"] or result["human_confirmed"] or result["electrical_union_eligible"])
    assert "component" not in item["pin_binding"]
    assert item["candidate_decision"]["status"] == "supported"
    sample = observed_item(item)
    assert set(item) - set(sample) == {"label_ranking", "candidate_decision", "lead_trace"}
    assert physical_sample_hash("source", item) == physical_sample_hash("source", sample)


@pytest.mark.parametrize("metadata", [
    {"include_audit": False}, {"analysis_status": "INCOMPLETE"}, {"incomplete_page_count": 1},
    {"clean_conclusion_allowed": False},
])
def test_partial_runs_and_stale_issues_cannot_auto_clear(metadata):
    case = _supported()
    assert decision.finalize(case, _run(**metadata), [], "source")["reason"] == "audit_incomplete"
    assert decision.finalize(case, _run(), [], None)["reason"] == "audit_incomplete"
    assert decision.finalize(case, _run(), None, "source")["reason"] == "audit_incomplete"
    assert decision.finalize(case, dict(_run(), issue_count=1), [], "source")["reason"] == "audit_incomplete"


@pytest.mark.parametrize("issue", [
    dict(related_pair_ids=["P"]), dict(primary_pair_id="P"), dict(values=["1QD1"]),
    dict(sheet_id="T", evidence_refs=[dict(sheet_id="S", point=[10, 0])]),
    dict(sheet_id="S", wire_handle="W"), dict(sheet_id="S", insert_handle="A"),
    dict(sheet_id="S", left_value="", right_value=""), dict(sheet_ids=["S"]), {},
])
def test_connected_or_unlocated_conflict_reopens_the_task(issue):
    result = decision.finalize(_supported(), dict(_run(), issue_count=1), [dict(issue, issue_id="I")], "source")
    assert result["reason"] == "audit_conflict" and result["issue_ids"] == ["I"]


def test_unrelated_issue_on_same_page_does_not_reopen_a_proven_lead():
    other = dict(sheet_id="S", sheet_ids=["S"], left_value="1QD2", right_value="1QD3",
                 evidence_refs=[dict(sheet_id="S", point=[20, 0])])
    result = decision.finalize(_supported(), dict(_run(), issue_count=1), [other], "source")
    assert result["status"] == "automatic"


@pytest.mark.parametrize("change", [
    dict(status="no_reference"), dict(status="missing_target"), dict(symbol_display=True), dict(local_pin=True),
    dict(native_handle="other"), dict(subject="terminal"), dict(distance=10), dict(height=float("nan")),
])
def test_missing_or_distant_text_still_reopens_a_rule_result(change):
    item = _supported()
    item["label_ranking"].update(change)
    assert decision.finalize(item, _run(), [], "source")["status"] == "review"
    item.pop("candidate_decision")
    check = decision.assess(item, SimpleNamespace(field=lambda *args: lead.Field(("p1",), ((1,),))), None)
    assert check["status"] == "review" and check["reason"].startswith("text_")


@pytest.mark.parametrize("key", ["sw_conflicts", "sw_wire_route_conflict", "terminal_identity_conflicts"])
def test_non_electrical_candidate_cannot_override_a_pair_conflict(key):
    item = _item()
    pair = SimpleNamespace(pair_kind="ordinary_pair", status="review", rationale="missing left candidate",
                           left_value=None, right_value="1QD1", evidence={})
    args = (item, {("F", "S", "P"): [pair]}, {}, SimpleNamespace(terminal=lambda: "1QD1"))
    assert _consistent_pairs(*args)
    pair.evidence[key] = [{"kind": "other_end_differs"}]
    assert not _consistent_pairs(*args)


def test_geometric_proof_is_mandatory_even_if_both_models_like_the_candidate():
    item = deepcopy(_supported())
    item["lead_trace"] = {"status": "review", "reason": "junction_unproven"}
    assert decision.assess(item, None, None)["reason"] == "junction_unproven"
    assert decision.finalize(item, _run(), [], "source")["status"] == "review"


def test_changing_the_expected_id_and_its_marker_cannot_steer_the_model_input():
    item = _offset()
    rays = []
    layout = SimpleNamespace(field=lambda scope, start, ray: rays.append((scope, start, ray)))
    decision.assess(item, layout, None)
    item["lead_trace"]["peer"].update(port_id="other", point=[10, -.01])
    item["lead_trace"]["gap"].update(declared_id="other", marker=[10, -.01])
    decision.assess(item, layout, None)
    assert rays == [(("F", "S"), [0, 0], (10, 0))] * 2


@pytest.mark.parametrize("change", [
    dict(margin=float("nan")), dict(margin=float("inf")), dict(margin=None), dict(size=1),
])
def test_an_incomplete_score_cannot_carry_a_lead_through_import(change):
    case = _offset()
    field = lead.Field(("p1", "p2"), ((1,), (-1,)))
    model = dict(hidden=[[1]], bias=[0], out=[4], version="test")
    case["candidate_decision"] = decision.assess(case, SimpleNamespace(field=lambda *args: field), model)
    assert decision.finalize(case, _run(), [], "source")["status"] == "automatic"
    case["candidate_decision"]["lead"].update(change)
    assert decision.finalize(case, _run(), [], "source")["reason"] == "expert_unverified"


def test_a_damaged_trace_is_quarantined_per_candidate(monkeypatch):
    invalid, valid = _item(), _item()
    invalid["lead_trace"]["path"] = [{"handle": "W"}]
    layout = SimpleNamespace(field=lambda *args: lead.Field(("p1",), ((1,),)))
    monkeypatch.setattr(lead, "LeadLayout", lambda *args: layout)
    monkeypatch.setattr(decision, "verify_peer_labels", lambda *a: None)
    result = decision.assess_candidates(SimpleNamespace(superworks=SimpleNamespace()),
                                        SimpleNamespace(ports=[invalid, valid]))
    assert result["supported"] == 1
    assert result["ranked"] == 0  # The only valid lead has just one possible peer.
    assert invalid["candidate_decision"]["reason"] == "trace_unavailable"
    assert valid["candidate_decision"]["status"] == "supported"


def test_verified_leads_do_not_consult_either_network(monkeypatch):
    item = _item()
    monkeypatch.setattr(decision, "verify_peer_labels", lambda *a: None)
    monkeypatch.setattr(lead, "bundled_model", lambda: pytest.fail("rule asked model"))
    summary = decision.assess_candidates(SimpleNamespace(), SimpleNamespace(ports=[item]))
    assert summary["ranked"] == 0 and summary["supported"] == 1
    assert "lead" not in item["candidate_decision"]


@pytest.mark.parametrize("changes", [
    dict(marker_length=.65), dict(unique=False), dict(declared_id="other"), dict(distance=.02),
    dict(marker=[10, .02]), dict(wire_handle="wrong"),
])
def test_offsets_fail_closed_even_with_a_confident_direction(changes):
    item = _offset()
    item["lead_trace"]["gap"].update(changes)
    assert decision.assess(item, None, None)["reason"] == "trace_unavailable"


def test_single_choice_and_missing_weights_do_not_confirm_a_gap():
    for ids in [("p1",), ("p1", "p2")]:
        layout = SimpleNamespace(field=lambda *args: lead.Field(ids, ()))
        assert decision.assess(_offset(), layout, None)["status"] == "review"


@pytest.mark.parametrize("group", ["unresolved", "candidates"])
@pytest.mark.parametrize(("changes", "blocked"), [
    ({}, True), (dict(target_file_id="F2"), False), (dict(target_sheet_id="S2"), False),
    (dict(ref_handle="other"), False), (dict(ref_port_number="3"), False),
    (dict(target_marker_handle="elsewhere"), False), (dict(strip_sheet_id="S"), False),
    (dict(ref_handle="remote", ref_port_number="1", target_marker_handle=None, target_port_id="p1"), True),
    (dict(ref_handle="remote", ref_port_number="1", target_marker_handle=None, target_port_id="p2"), False),
])
def test_open_strip_reference_vetoes_only_the_physical_pin_it_names(monkeypatch, changes, blocked, group):
    case = _supported()
    case["pin_binding"]["marker_handle"] = "M"
    case["lead_trace"]["peer"]["local_number"] = "1"
    ref = dict(target_file_id="F", target_sheet_id="S", ref_handle="A", ref_port_number="2",
               target_marker_handle="M", strip_sheet_id="T", strip_file_id="G", strip_identity="1QD1")
    ref.update(changes)
    data = SimpleNamespace(connect_dots=[], wire_route_rows=[])
    monkeypatch.setattr(LeadEvidence, "check", lambda self, item: deepcopy(item["lead_trace"]))
    trace_candidates([case], None, data, [], {group: [ref]})
    result = decision.finalize(case, _run(), [], "source")
    assert result["reason"] == ("open_references" if blocked else "lead_verified")


def test_strip_claim_names_the_component_it_actually_references():
    from dwg_audit.audit.native_pin_binding import _strip_check

    peer = dict(insert_handle="J", marker_handle="n", port_id="peer", identity="1QD1",
                label_handle="L", pin_text_handle="T")
    binding = dict(peer=peer, marker_handle="m", local_number="2", wire_handle="w")
    link = dict(native_resolution="verified_wire_peer", relation="continuity_conn", target_wire_contact=True,
                target_identity="1QD1", target_marker_handle="m", target_wire_handle="w", ref_port_number="2",
                supporting_pair_ids=["P1"], far_values=["1QD1"], wire_peer=dict(peer, pin_handle="T"))
    assert _strip_check(link, binding)
    assert not _strip_check(dict(link, target_identity="K-2", native_resolution="verified_slot"), binding)
    assert not _strip_check(dict(link, wire_peer=dict(link["wire_peer"], port_id="other")), binding)
    trace = dict(peer=peer, path=[dict(handle="w")])
    binding["component"] = dict(identity="K-2", label_handle="CL", pin_text_handle="CP")
    assert _matches_local_reference(link, binding, trace)
    slot = dict(link, native_resolution="verified_slot", target_identity="K-2",
                target_pin_identity="K-2", target_label_handle="CL", target_pin_text_handle="CP")
    assert _matches_local_reference(slot, binding, trace)
    for change in (dict(target_identity="1QD1"), dict(target_wire_handle="other"),
                   dict(target_label_handle="L"), dict(wire_peer=dict(link["wire_peer"], port_id="other"))):
        assert not _matches_local_reference(dict(slot, **change), binding, trace)


def test_verified_strip_group_membership_is_not_a_second_direct_pointer():
    scope = "F", "S"
    peer = SimpleNamespace(registered=SimpleNamespace(record_id="p"), terminal=lambda: "X1",
                           number="2", owner=(*scope, "A"))
    check = dict(file_id="G", sheet_id="T", other="Y3")
    row = SimpleNamespace(file_id="H", sheet_id="U", record_id="row", row_handle="rh",
                          endpoint_identity="Y3", validation=dict(reciprocal_ok=True, handle_resolved=True,
                          header_mismatch=False), connections=[dict(reciprocal_ok=True, normalized="X1")],
                          cross_page_refs=[dict(reciprocal_ok=True, handle="A", port_number="2", text_handle="txt")])
    direct = dict(target_file_id="F", target_sheet_id="S", target_port_id="p", strip_file_id="H",
                  strip_sheet_id="U", relation="continuity_conn", covers_target=True, target_wire_contact=True,
                  ref_handle="A", ref_port_number="2", target_identity="X1", strip_identity="Y3",
                  strip_record_id="row", strip_row_handle="rh", ref_text_handle="txt", supporting_pair_ids=["P"])
    group = dict(direct, relation="continuity_group", covers_target=False, equivalence="target_in_group",
                 strip_identity="Y4")
    data = SimpleNamespace(strip_rows=[row], wire_route_rows=[], connect_dots=[])
    pair = SimpleNamespace(file_id="H", sheet_id="U", pair_id="P", left_value="X1", right_value="Y3",
                           status="pass", evidence={})
    def pointer(*links):
        evidence = LeadEvidence(None, data, [pair], cross_page=dict(links=links))
        return evidence._strip_pointer(scope, peer, check)

    assert pointer(direct, group)["pair_ids"] == ["P"]
    assert pointer(group) is None
    assert pointer(direct, dict(direct, strip_identity="Y4")) is None
    assert pointer(direct, dict(group, target_identity="other")) is None


def test_a_frame_edge_is_not_a_wire_and_a_crossing_is_not_a_junction():
    assert _overlaps_edge((1, 1, 4, 4), (3, 3, 0, 0))
    assert not _overlaps_edge((1, 1, 4, 4), (4, 4, 5, 5))
    assert not _overlaps_edge((1, 1, 4, 4), (4, 1, 1, 4))


def test_ordinary_terminal_requires_a_local_pointer_and_does_not_imply_a_device():
    case = _offset()
    case["lead_trace"].update(scope="physical_lead", reference="local")
    field = lead.Field(("p1", "p2"), ((1,), (-1,)))
    model = dict(hidden=[[1]], bias=[0], out=[4], version="test")
    case["candidate_decision"] = decision.assess(case, SimpleNamespace(field=lambda *args: field), model)
    assert decision.finalize(case, _run(), [], "source")["scope"] == "physical_lead"
    case["lead_trace"]["reference"] = "peer"
    assert decision.finalize(case, _run(), [], "source")["status"] == "review"


def test_advisory_rays_cannot_prove_a_missing_record():
    case = _item()
    case["lead_trace"] = dict(status="review", reason="missing_record", ray=[[0, 0], [10, 0]])
    field = lead.Field(("p1", "p2"), ((1,), (-1,)))
    model = dict(hidden=[[1]], bias=[0], out=[4], version="test")
    layout = SimpleNamespace(field=lambda *args: field, names={(("F", "S"), "p1"): "1QD1"})
    result = decision.assess(case, layout, model)
    assert result["lead"]["suggestion"] == "1QD1"
    assert result["reason"] == "missing_record" and result["status"] == "review"
