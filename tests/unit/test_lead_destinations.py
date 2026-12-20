"""Independent drawn and declared destinations, including adverse physical cases."""
from copy import deepcopy
import json
from types import SimpleNamespace as Row

import pytest

from dwg_audit import candidate_decision as decision
from dwg_audit.audit.lead_evidence import _Drawing, trace_candidates
from dwg_audit.audit.native_pin_binding import NativePinIndex
from dwg_audit.desktop.coverage_review import _problem_page
from dwg_audit.prelabel_schema import observed_item

SCOPE = ("file", "sheet")


def line(handle, a, b):
    return Row(file_id="file", sheet_id="sheet", handle=handle, line_id=handle,
               source_entity_type="LINE", source_block_name=None, layer="CONNECT", dxf_visible=True,
               native_wire_style=None, start_x=a[0], start_y=a[1], end_x=b[0], end_y=b[1])


def test_walk_is_whole_page_with_no_partial_result_at_limit():
    lines = [line(str(i), (i, 0), (i + 1, 0)) for i in range(55)]
    index = NativePinIndex(Row(), lines, {SCOPE})
    page = _Drawing(index, [], SCOPE)
    assert len(page.walk("0")[1]) == 55
    assert page.walk("0", limit=55) == ("limit", {}, {})
    assert page.walk("0", limit=32) == ("limit", {}, {})


@pytest.mark.parametrize("y", [0, -2])
@pytest.mark.parametrize("visible", [True, False])
def test_tee_and_cross_need_visible_dot(y, visible):
    lines = [line("a", (0, 0), (5, 0)), line("b", (2, y), (2, 2)), line("c", (5.02, 0), (8, 0))]
    index = NativePinIndex(Row(), lines, {SCOPE})
    dot = Row(handle="D", file_id="file", sheet_id="sheet", x=2, y=0, validation={"visible_planar": visible})
    page = _Drawing(index, [dot], SCOPE)
    status, links, _ = page.walk("a")
    assert status == "complete"
    assert set(links) == ({"a", "b"} if visible else {"a"})
    if visible:
        assert page.path(links, "b")[0]["junction_point"] == [2, 0]


def example(*, multi=False, wrong=False, number="1", source=True, extra=False, disconnected=False):
    lines = [line("W", (0, 0), (4, 0)), line("T", (4, .02 if disconnected else 0), (4, 4))]
    if multi or extra:
        lines.append(line("U", (4, 0), (6, 0)))
    contact = dict(wire_handle="W", wire_side=0, x=0, y=0)
    marker = dict(marker_handle="M", number="1", start=(-.5, 0), end=(.5, 0), wire_contacts=[contact])
    refs = {(*SCOPE, "A1"): dict(visible=True, block_name="K", point_markers=["M"], pin_texts={},
                                  label_reference="zero", pin_references={})}
    symbol = dict(file_id="file", sheet_id="sheet", insert_handle="A1", markers=[marker])
    ports, ends = [], []
    for h, wire, x, y, seq in [("B1", "T", 4, 4, "1"), ("B2", "U", 6, 0, "2")]:
        label = dict(handle="L" + seq, normalized="Q" + seq, resolved=True)
        refs[*SCOPE, h] = dict(visible=True, label=label, label_reference="reciprocal", point_markers=["N"])
        ports.append(Row(file_id="file", sheet_id="sheet", insert_handle=h, marker_handle="N",
                         category="端子", port_number="1", record_id=h, instance_path="/" + h,
                         start_x=x - .5, end_x=x + .5, start_y=y, end_y=y, endpoint_identity="Q" + seq,
                         label=label, pin={}, reason_codes=[], validation=dict(definition_path="/" + h,
                         reciprocal_ok=True, handle_resolved=True, stale_suspect=False),
                         wire_contacts=[dict(wire_handle=wire, wire_side=1, x=x, y=y)]))
        if multi or (h == "B2") == wrong:
            ends.append(dict(file_id="file", terminal_handle=h, terminal_handle_kind="INSERT", port_number="1",
                             category="端子", status="resolved", identity_source="sw_port", port_ids=[h],
                             identity="Q" + seq, device="Q", seq=number if h == "B1" else seq))
    route = dict(file_id="file", sheet_id="sheet", source_kind="LOGGEN", record_id="R", source_handle="H",
                 lineno_raw="未定义A1:1", end_count=len(ends), ends_json=json.dumps(ends),
                 wire_handles_json=json.dumps(["W", "T", "U"] if multi else ["W", "T"]))
    sw = Row(ports=ports, native_symbol_refs=refs, cross_page_native_inserts=[symbol],
             wire_route_rows=[route], connect_dots=[])
    index = NativePinIndex(sw, lines, {SCOPE})
    item = dict(file_id="file", sheet_id="sheet", coverage_status="candidate", definition="K", port_id="candidate",
                insert_handle="A1", instance_path="K[A1]", coordinates=[[0, 0]], wire_contacts=[contact],
                in_audit_scope=True, electrical_union_eligible=False, reason_codes=["TARGET_WIRE_GEOMETRY_VERIFIED"],
                native_evidence=dict(wire_id="line", terminal_handle="M" if source else "unproven",
                                     wire_handle="W", pairs=[]))
    item["pin_binding"] = index.bind(item)
    trace_candidates([item], index, sw, [], {})
    return item, sw


def assess(item, issues=()):
    item["label_ranking"] = dict(status="verified_reference", native="Q1", native_handle="L1",
                                 subject="peer", height=1, distance=1)
    item["candidate_decision"] = decision.assess(item, None, None)
    run = dict(status="completed", issue_count=len(issues), metadata=dict(
        include_audit=True, analysis_status="COMPLETE", clean_conclusion_allowed=True))
    return decision.finalize(item, run, issues, "dwg")


def test_physical_lead_requires_two_complete_witnesses_and_audit():
    item, _ = example()
    trace = item["lead_trace"]
    assert trace["proof"] == "geometry_and_record" and "peer" not in item["pin_binding"]
    assert trace["comparison"] == "agree" and trace["peer"]["identity"] == "Q1"
    assert [s["handle"] for s in trace["path"]] == ["W", "T"]
    result = assess(item)
    assert result["status"] == "automatic" and result["scope"] == "physical_lead"
    assert not result["electrical_union_eligible"] and "lead" not in result
    assert "lead_trace" not in observed_item(item)
    assert assess(item, [dict(sheet_id="sheet", wire_handle="T")])["reason"] == "audit_conflict"
    trace["open_references"] = [{"sheet_id": "U"}]
    assert assess(item)["reason"] == "open_references"


@pytest.mark.parametrize("mutation", ["cad", "geometry", "path", "record", "proof", "source"])
def test_incomplete_or_altered_import_cannot_clear(mutation):
    item, _ = example()
    t = item["lead_trace"]
    if mutation in ("cad", "geometry"):
        t[mutation]["terminals"].clear()
    elif mutation == "path":
        t["path"][0]["segment"][2] -= .02
    elif mutation == "source":
        item["pin_binding"]["point"][0] += .02
    elif mutation == "record":
        t["cad"]["record_count"] = 2
    else:
        t.pop("proof")
    assert assess(item)["status"] == "review"


@pytest.mark.parametrize("changes", [
    dict(multi=True), dict(wrong=True), dict(source=False), dict(number="9"),
    dict(extra=True), dict(disconnected=True),
])
def test_no_clear_for_multiple_destinations_conflicts_or_missing_contact(changes):
    item, _ = example(**changes)
    t = item["lead_trace"]
    result = assess(item)
    assert result["status"] == "review" and "lead" not in result
    if changes.get("multi"):
        assert t["comparison"] == "agree" and len(t["geometry"]["terminals"]) == 2
    if changes.get("wrong"):
        assert t["comparison"] == "conflict"
        assert t["geometry"] == example()[0]["lead_trace"]["geometry"]
        assert t["cad"]["terminals"][0]["port_id"] == "B2"
    if "source" in changes:
        assert result["reason"] == "own_marker_unproven"


def test_missing_drawn_text_stops_a_new_multiline_peer(monkeypatch):
    item, sw = example()
    monkeypatch.setattr(decision.terminal_lead_ranker, "bundled_model", lambda: pytest.fail("model called"))
    decision.assess_candidates(Row(superworks=sw, texts=[]), Row(ports=[item]))
    assert item["candidate_decision"]["reason"] == "text_missing_target"
    assert item["label_ranking"]["native_handle"] == "L1"


def test_no_model_advice_for_multiline_or_known_switch_contact():
    for trace in [dict(geometry=dict(status="complete", wire_handles=["a", "b"])),
                  dict(cad=dict(wire_handles=["a", "b"])), dict(geometry=dict(status="limit")),
                  dict(reason="missing_peer_number"), dict(comparison="geometry")]:
        trace.update(ray=[[0, 0], [1, 0]], status="review")
        assert "lead" not in decision.assess(dict(lead_trace=trace), None, None)


def test_conflict_priority_does_not_promote_unrelated_members_of_same_symbol():
    def entry(key, reason, comparison=None):
        return dict(item_id=key, definition="K", sheet_id="S", pin_binding=dict(local_number="1"),
                    lead_trace=dict(comparison=comparison), candidate_decision=dict(status="review", reason=reason))
    mixed = [entry("z", "foreign_branch"), entry("x", "record_number_mismatch", "conflict"),
             entry("b", "foreign_branch", "conflict"), entry("y", "record_number_mismatch", "agree")]
    ordered, _, sizes = _problem_page(deepcopy(mixed), 0, 10)
    assert sizes == [1, 1, 1, 1]
    assert [row["item_id"] for row in ordered] == ["b", "x", "y", "z"]
