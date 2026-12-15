import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from dwg_audit.audit.native_branch_nets import _SchematicGeometry
from dwg_audit.audit.native_component_nets import (
    NativeContactRecords, bind_component_nets, compare_component_nets, consolidate_net_reviews,
)
from test_native_branches import native_relation


def _references(view_target="7n303", member="K9-7", file="F0"):
    proof = dict(file_id=file, sheet_id="S0", declared_component="K9-7", declared_terminals=["7n301", "7n303"],
                 declared_sites={"AA": "7n301", "BB": "7n303"}, reason=None)
    view = native_relation("VIEW", "K9-7", view_target, port="7", part="R")
    row = [native_relation("B" + str(i), "7n303", value, port="303", raw=f"7n301,{member}", part="A", connection="C")
           for i, value in enumerate(("7n301", member))]
    for p in row:
        p.sheet_id, p.file_id = "S2", "F2"
        p.evidence["physical_identity_binding"] = {"canonical": "7n303"}

    def pointer(pair):
        sw = pair.evidence["superworks"]
        here = dict(role="LOCAL", terminal_handle=sw["symbol_handle"], port_ids=[sw["port_id"]],
                    file_id=pair.file_id, port_number=sw["port_number"], identity=pair.left_value,
                    status="resolved", identity_source="sw_port")
        far = dict(role="FAR", terminal_handle="AA", port_ids=["AA:2"], file_id=file, far_source="cross_page",
                   category="装置端子", identity="7n301", status="resolved", identity_source="sw_port")
        return dict(file_id=pair.file_id, sheet_id=pair.sheet_id, source_kind="PCL", source_handle="ABC",
                    owner_handle=sw["symbol_handle"], logical_pin=sw["port_number"],
                    wire_handle=sw["connect_line_handle"], ends_json=json.dumps([here, far]))

    return proof, [view, *row], [pointer(view), pointer(row[0])]


@pytest.mark.parametrize("change", ["missing", "wrong_leader", "same_name", "another_contact", "duplicate_pointer",
                                    "another_instance", "duplicate_net", "unverified", "not_reciprocal"])
def test_same_text_does_not_link_unrelated_instances(change):
    proof, pairs, pointers = _references("7n311")
    proofs = [proof]
    if change == "missing":
        pointers.pop()
    elif change == "wrong_leader":
        pointers[0]["wire_handle"] = "WRONG"
    elif change == "same_name":
        for pointer in pointers:
            ends = json.loads(pointer["ends_json"])
            ends[1]["file_id"] = "F9"
            pointer["ends_json"] = json.dumps(ends)
    elif change == "another_contact":
        ends = json.loads(pointers[0]["ends_json"])
        ends[1]["port_ids"] = ["AA:1"]
        pointers[0]["ends_json"] = json.dumps(ends)
    elif change == "duplicate_pointer":
        pointers.append(pointers[0])
    elif change == "another_instance":
        for pointer in pointers:
            ends = json.loads(pointer["ends_json"])
            ends[1]["terminal_handle"] = "AC"
            pointer["ends_json"] = json.dumps(ends)
    elif change == "duplicate_net":
        proofs.append(deepcopy(proof))
    elif change == "unverified":
        pairs[1].evidence.pop("physical_identity_binding")
    else:
        pairs[1].evidence["external_endpoint_raw"] = "7n301"
    assert not list(compare_component_nets(proofs, pairs, pointers))


@pytest.mark.parametrize("target,member,reason,expected", [
    ("7n303", "K9-7", None, "confirmed"), ("7n0303", "K9-7", None, "confirmed"),
    ("7n311", "K9-7", None, "conflict"), ("7n303", "K8-7", None, "conflict"),
    ("7n311", "K9-7", "drawn_ports_disconnected", "review"),
    ("7n303", "K9-7", "component_text_unverified", "review"),
    ("7n301", "K9-7", None, "review"),
])
def test_different_project_names_and_changed_destinations(target, member, reason, expected):
    proof, pairs, pointers = _references(target, member)
    proof["reason"] = reason
    unrelated = dict(proof, file_id="F9")
    result, = compare_component_nets([proof, unrelated], reversed(pairs), reversed(pointers))
    assert result[0]["file_id"] == "F0" and result[-1] == expected


def test_rebinding_drops_stale_proof_if_the_declaration_was_removed():
    row = {"source_kind": "LOGGEN", "component_net_json": "old", "end_count": 2}
    bind_component_nets(SimpleNamespace(wire_route_rows=[row]), [])
    assert "component_net_json" not in row


def test_same_names_or_an_extra_incoming_pair_do_not_hide_a_review():
    def review(*related):
        return SimpleNamespace(rule_id="R-MANY-TO-ONE", severity="review", evidence={}, pair_id="A",
                               related_pair_ids=list(related), evidence_refs=[], sheet_ids=[])
    conflict = SimpleNamespace(rule_id="R-CROSS-PAGE-CONFLICT", severity="critical", sheet_ids=[],
        evidence={"component_net": {"incoming_pair_ids": ["A", "B"]}})
    same, extra, different = review("B"), review("B", "C"), review("D")
    assert consolidate_net_reviews([same, conflict, extra, different]) == [conflict, extra, different]


def test_junction_requires_an_actual_point_or_coincident_wire_ends():
    def walk(delta, dots):
        lines = [dict(handle="A", line_id="A", start_x=0., start_y=0., end_x=5., end_y=0.),
                 dict(handle="B", line_id="B", start_x=3., start_y=delta, end_x=3., end_y=4.)]
        return _SchematicGeometry(lines, [], dots).predecessors("A")
    dot = {"handle": "D", "x": 3., "y": 0.}
    assert "B" in walk(0, [dot])
    assert "B" not in walk(0, [])
    assert "B" not in walk(.02, [dot])
    assert "B" not in walk(0, [dict(dot, validation={"visible_planar": False})])


def _check_record(label="未定义AA:2", *, changes=None, anonymous=False, duplicate=False, branch=None):
    scope = ("F", "S")
    peer = dict(port_id="PIN", insert_handle="BB", local_number="1", category="端子")
    if not anonymous:
        peer["identity"] = "7QD8"
    binding = dict(insert_handle="AA", local_number="2", wire_handle="A", peer=peer)
    end = dict(file_id="F", terminal_handle="BB", terminal_handle_kind="INSERT", port_number="1",
               category="端子", port_ids=["PIN"], status="no_identity" if anonymous else "resolved",
               identity=peer.get("identity"), identity_source=None if anonymous else "sw_port",
               device="" if anonymous else "7QD", seq="" if anonymous else "8")
    end.update(changes or {})
    route = dict(file_id="F", sheet_id="S", record_id="R", source_handle="FF", source_kind="LOGGEN",
                 end_count=1, lineno_raw=label, ends_json=json.dumps([end]),
                 wire_handles_json=json.dumps(["A", "B"] if branch else ["A"]))
    lines = {}
    offset = .02 if branch == "cut" else 0.
    for handle, coordinates in (("A", (0., 0., 5., 0.)), ("B", (2., offset, 2., 3.))):
        x, y, a, b = coordinates
        lines[(*scope, handle)] = [SimpleNamespace(handle=handle, line_id=handle, layer="CONNECT",
            start_x=x, start_y=y, end_x=a, end_y=b)]
    dot = SimpleNamespace(file_id="F", sheet_id="S", x=2., y=0., handle="CC",
                          validation=dict(visible_planar=branch in {"dot", "cut"}))
    data = SimpleNamespace(wire_route_rows=[route] * (2 if duplicate else 1), connect_dots=[dot])
    result = NativeContactRecords(data, SimpleNamespace(lines=lines)).check(scope, binding)
    assert "identity" not in binding and "component" not in binding
    return result


@pytest.mark.parametrize("label,reference,anonymous", [
    ("未定义AA:2", "local", False), ("未定义BB:1", "peer", False), ("未定义BB:1", "peer", True),
])
def test_a_one_end_record_can_confirm_the_wire_but_cannot_name_the_contact(label, reference, anonymous):
    result = _check_record(label, anonymous=anonymous)
    assert result["status"] == "verified" and result["reference"] == reference
    assert "identity" not in result


@pytest.mark.parametrize("changes", [
    dict(port_number="2"), dict(terminal_handle="AA"), dict(file_id="OTHER"), dict(port_ids=["OTHER"]),
    dict(identity_source="text"), dict(identity="7QD9"), dict(seq="9"), dict(category="装置端子"),
])
def test_same_wire_cannot_corroborate_a_different_terminal(changes):
    assert _check_record(changes=changes)["status"] == "review"


def test_wire_reference_must_address_a_local_endpoint_unambiguously():
    assert _check_record("未定义AA:1") is None
    assert _check_record("未定义AA:2_01") is None
    assert _check_record(duplicate=True)["reason"] == "competing_records"


def test_recorded_tee_needs_the_actual_junction():
    assert _check_record(branch="dot")["status"] == "verified"
    assert _check_record(branch="hidden")["reason"] == "record_wires_disconnected"
    assert _check_record(branch="cut")["reason"] == "record_wires_disconnected"
