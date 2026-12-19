from dataclasses import replace

import ezdxf
import pytest

from dwg_audit.audit.rules import build_issues
from dwg_audit.audit.superworks_extractor import extract_superworks_pairs
from dwg_audit.domain.models import Pair
from dwg_audit.extract.superworks_semantics import (
    PART_MARKER_CONNECT_METHOD,
    bind_text_ids,
    corroborate_internal_pin_identities,
)
from test_superworks_extractor import page
from test_superworks_semantics import extract, text_items, xdata
from test_table_extractor import _make_diagonal_line


def _drawing(destination="5-16XD2 &", *, damage=None):
    doc = ezdxf.new()
    layout = doc.modelspace()
    block = doc.blocks.new("GENERIC DEVICE")
    marker = block.add_lwpolyline([(-.5, 0), (.5, 0)], close=True)
    xdata(marker, "LD_SYMB1LIB_TERMPOINT", [(1000, "703")])
    xdata(marker, "LD_PARTLIB_DOTCONDIRECT", [(1000, "right")])
    insert = layout.add_blockref(block.name, (10, 10))
    xdata(insert, "LDPARTLAYT_PART", [(1000, "")])
    body = layout.add_text("5-16n", dxfattribs={"insert": (10, 22), "height": 2.5})
    xdata(insert, "LDPARTLAYT_PARTLABEL_HANDLE", [(1005, body.dxf.handle)])
    xdata(body, "LDPARTLAYT_PART_HANDLE", [(1005, insert.dxf.handle)])
    leader = layout.add_line((11, 10), (10, 10))
    label = layout.add_text(destination, dxfattribs={"insert": (11, 10), "height": 2.5})
    for entity in (leader, label):
        xdata(entity, "LD_ConnectLine", [(1000, "")])

    if damage == "unresolved_instance":
        body.dxf.text = "?"
    elif damage == "nonreciprocal":
        body.discard_xdata("LDPARTLAYT_PART_HANDLE")
    elif damage == "off_anchor":
        leader.dxf.start = (12, 10)
    elif damage == "side_contact":
        leader.dxf.end = (10, 10.2)
    elif damage == "hidden":
        label.dxf.invisible = 1
    elif damage == "duplicate_port":
        duplicate = block.add_lwpolyline([(-.5, 8), (.5, 8)])
        xdata(duplicate, "LD_SYMB1LIB_TERMPOINT", [(1000, "703")])
    elif damage == "competing_port":
        duplicate = block.add_lwpolyline([(-.5, 0), (.5, 0)])
        xdata(duplicate, "LD_SYMB1LIB_TERMPOINT", [(1000, "705")])
    elif damage == "competing_text":
        other = layout.add_text("5-16XD3", dxfattribs={"insert": (11, 10), "height": 2.5})
        xdata(other, "LD_ConnectLine", [(1000, "")])

    return doc, body, marker, leader, label


def _local_pairs(destination="5-16XD2 &", *, damage=None):
    doc, body, marker, leader, label = _drawing(destination, damage=damage)
    data = extract(doc)
    texts = text_items(doc)
    bind_text_ids(data, texts)
    corroborate_internal_pin_identities(data)
    start, end = leader.dxf.start, leader.dxf.end
    line = _make_diagonal_line("LEAD", start.x, start.y, end.x, end.y)
    line.handle = leader.dxf.handle
    if damage == "unbound_line":
        line.handle = "OTHER"
    pairs, _, _ = extract_superworks_pairs(
        data, pages=[replace(page(), sheet_category="背板接线图")], texts=texts,
        lines=[line], line_groups=[], pairs=[], table_mappings=[], native_only=True,
    )
    return pairs, (body.dxf.handle, marker.dxf.handle, leader.dxf.handle, label.dxf.handle)


def test_device_port_is_admitted_from_local_part_marker_and_anchored_leader():
    (pair,), handles = _local_pairs()
    assert (pair.left_value, pair.right_value, pair.status) == ("5-16n703", "5-16XD2", "pass")
    witness = pair.evidence["physical_pin_witness"]
    assert witness["source"] == PART_MARKER_CONNECT_METHOD
    assert tuple(witness[key] for key in ("instance_label_handle", "marker_handle", "connect_line_handle",
                                          "destination_handle")) == handles
    assert witness["destination_text_id"] == pair.right_text_id
    assert pair.evidence["independent_pin_verification"] is True
    assert pair.evidence["electrical_union_eligible"] is False
    assert [pair.left_coord_x, pair.right_coord_x] == [10, 11]


@pytest.mark.parametrize("damage", [
    "unresolved_instance", "nonreciprocal", "off_anchor", "side_contact", "hidden",
    "duplicate_port", "competing_port", "competing_text", "unbound_line",
])
def test_incomplete_part_marker_leader_is_not_promoted(damage):
    assert _local_pairs(damage=damage)[0] == []


def _wire_counterpart(destination, *, verified=True, swapped=False, same_file=False):
    left, right = ("5-16n703", destination) if swapped else (destination, "5-16n703")

    def endpoint(value, text_id):
        return {
            "value": value, "candidate_values": [value], "text_id": text_id, "port_ids": [f"P{text_id}"],
            "wire_touched": True, "validation": {"handle_resolved": True, "reciprocal_ok": verified},
        }

    return Pair(
        "WIRE", None, "S2", "F1" if same_file else "F2", None, left, right, .99, "pass", "",
        left_text_id="T1", right_text_id="T2", pair_kind="wire_component_mapping",
        evidence={"source": "superworks", "native_resolution_state": "RESOLVED",
                  "superworks": {"source": "superworks", "left": endpoint(left, "T1"), "right": endpoint(right, "T2")}},
    )


def _cross_page(*pairs):
    return [issue for issue in build_issues(list(pairs), [], [], {"rules": {"enable": ["R-CROSS-PAGE-CONFLICT"]}})
            if issue.rule_id == "R-CROSS-PAGE-CONFLICT"]


@pytest.mark.parametrize("swapped", [True, False])
def test_changed_local_terminal_compares_against_verified_pin_in_either_orientation(swapped):
    (local,), _ = _local_pairs("5-16XD3")
    assert _cross_page(local, _wire_counterpart("5-16XD3", swapped=swapped)) == []
    assert _cross_page(local, _wire_counterpart("5-16XD2", swapped=swapped, verified=False)) == []
    assert _cross_page(local, _wire_counterpart("5-16XD2", swapped=swapped, same_file=True)) == []
    issue, = _cross_page(local, _wire_counterpart("5-16XD2", swapped=swapped))
    assert issue.primary_pair_id == local.pair_id
    assert {ref["pair_id"] for ref in issue.evidence_refs} == {local.pair_id, "WIRE"}
    assert issue.evidence["device_port"] == "5-16n703"
    assert issue.evidence["conflicting_values"] == ["5-16XD2", "5-16XD3"]
