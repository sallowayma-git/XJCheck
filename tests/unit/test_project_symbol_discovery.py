import json
from dataclasses import asdict

import ezdxf

from dwg_audit.audit.project_symbol_discovery import discover_project_symbol_ports
from dwg_audit.audit.symbol_registry import definition_fingerprint_from_children
from dwg_audit.domain.models import SheetRecord
from dwg_audit.extract.primitive_normalizer import normalize_document_primitives


def _page(file_id="F1", sheet_id="S1"):
    return SheetRecord(sheet_id, file_id, "sheet.dxf", 1, "1", "schematic", None, "primary", "test", True)


def _draw(instance_wires, *, competitor=None, file_id="F1", sheet_id="S1"):
    doc = ezdxf.new()
    modelspace = doc.modelspace()
    owners = []
    for index, wire in enumerate(instance_wires):
        shifted = 5 * index
        name = f"vendor-variant-{index}"
        body = doc.blocks.new(name, base_point=(shifted, 0))
        body.add_lwpolyline([(shifted, 0), (shifted + 4, 0), (shifted + 4, 4), (shifted, 4)], close=True)
        body.add_line((shifted + 4, 2), (shifted + 6, 2))
        body.add_text(f"label varies {index}", dxfattribs={"insert": (shifted, 2)})
        placement = (20 * index, 40)
        if index == 2:
            insert = modelspace.add_blockref(name, placement, dxfattribs={"rotation": 90, "xscale": -1})
        else:
            insert = modelspace.add_blockref(name, placement)
        owners.append(insert.dxf.handle)
        transform = insert.matrix44()
        point = transform.transform((shifted + 6, 2, 0))
        if wire:
            modelspace.add_line(point, transform.transform((shifted + 10, 2, 0)))
        if competitor == index:
            modelspace.add_line(point, transform.transform((shifted + 6, 4, 0)))
    rows = normalize_document_primitives(doc, sheet_id=sheet_id, file_id=file_id,
                                         reader_backend="test", reader_version=None)
    return rows, owners


def _by_owner(candidates, owner):
    return next(item for item in candidates if item["instance_path"].endswith(f"[{owner}]"))


def test_held_out_repeated_body_slot_uses_distinct_instances_and_independent_wire():
    rows, owners = _draw([True, True, True, False])
    results = discover_project_symbol_ports("project", [_page()], rows)
    target = _by_owner(results, owners[2])
    assert target["reason_codes"] == ["PROJECT_REPEATED_PORT_SLOT", "TARGET_WIRE_GEOMETRY_VERIFIED"]
    assert target["coordinates"][0] == [38.0, 34.0]
    assert target["evidence"]["slot_local"] == [[6.0, 2.0], [4.0, 2.0]]
    assert target["evidence"]["body_size"] == [6.0, 4.0]
    assert target["evidence"]["body_segment_count"] == 5
    original = _by_owner(results, owners[0])
    assert original["marker_handle"] == target["marker_handle"]
    assert original["evidence"]["slot_local"] == target["evidence"]["slot_local"]
    assert len(target["wire_contacts"]) == 1
    assert [item["definition"] for item in target["evidence"]["peer_observations"]] == [
        "vendor-variant-0", "vendor-variant-1",
    ]
    assert all(peer["wire_contact"]["wire_handle"] != target["wire_contacts"][0]["wire_handle"]
               for peer in target["evidence"]["peer_observations"])
    assert target["coverage_status"] == "candidate"
    without_wire = _by_owner(results, owners[3])
    assert without_wire["reason_codes"][-1] == "TARGET_WIRE_UNOBSERVED"
    assert without_wire["wire_contacts"] == []


def test_ambiguous_target_and_known_native_port_are_never_attached():
    rows, owners = _draw([True, True, True], competitor=2)
    results = discover_project_symbol_ports("project", [_page()], rows)
    target = _by_owner(results, owners[2])
    assert target["reason_codes"][-1] == "TARGET_WIRE_AMBIGUOUS"
    assert len(target["evidence"]["competing_primitives"]) == 2
    assert target["wire_contacts"] == []
    port = {"file_id": "F1", "sheet_id": "S1", "instance_path": f"/{owners[2]}",
            "coordinates": [[38.0, 33.9], [38.0, 34.1]]}
    assert discover_project_symbol_ports("project", [_page()], rows, known_ports=[port]) == []


def test_single_peer_and_coincident_copies_do_not_teach_slots():
    rows, _ = _draw([True, False, False])
    assert discover_project_symbol_ports("project", [_page()], rows) == []
    copies, _ = _draw([True, False, False], file_id="F2", sheet_id="S2")
    assert discover_project_symbol_ports("project", [_page(), _page("F2", "S2")], rows + copies) == []
    assert discover_project_symbol_ports("another_project", [_page("F2", "S2")], rows + copies) == []


def test_native_peer_is_provenance_and_foreign_port_is_competition():
    rows, owners = _draw([True, True, True])
    ports = [
        {"file_id": "F1", "sheet_id": "S1", "port_id": "peer", "instance_path": f"/{owners[0]}",
         "coordinates": [[6.0, 42.0]]},
        {"file_id": "F1", "sheet_id": "S1", "port_id": "foreign", "instance_path": "/AAB",
         "coordinates": [[38.0, 34.0]]},
    ]
    results = discover_project_symbol_ports("project", [_page()], rows, known_ports=ports)
    assert len(results) == 1
    target = _by_owner(results, owners[2])
    assert target["reason_codes"][-1] == "TARGET_WIRE_AMBIGUOUS"
    assert target["wire_contacts"] == []
    assert target["evidence"]["peer_observations"][0]["existing_port_ids"] == ["peer"]
    assert target["evidence"]["competing_primitives"][0]["physical_port_id"] == "foreign"


def test_approved_port_requires_exact_definition_and_local_wire(tmp_path):
    rows, owners = _draw([True, True])
    fingerprint = definition_fingerprint_from_children([
        asdict(row) for row in rows if row.parent_handle == owners[0]
    ])
    library = tmp_path / "library.json"
    approved = {
        "family": "relay", "version": "test", "fingerprint": fingerprint,
        "definition_names": ["vendor-variant-0", "vendor-variant-1"],
        "registry_status": "REGISTERED", "annotation_status": "HUMAN_CONFIRMED",
        "sources": [{"source_id": "review", "source_kind": "review", "locator": "source.dxf"}],
        "ports": [{"port_id": "12", "local_position": [6, 2, 0], "outward_direction": [1, 0, 0],
                   "port_type": "SIGNAL", "source_ids": ["review"], "annotation_status": "HUMAN_CONFIRMED"}],
    }
    library.write_text(json.dumps({"symbols": [approved]}), encoding="utf-8")
    config = {"symbol_library": {"path": str(library)}}
    results = discover_project_symbol_ports("project", [_page()], rows, config=config)
    assert len(results) == 1
    target = _by_owner(results, owners[0])
    assert target["reason_codes"] == ["APPROVED_SYMBOL_PORT", "TARGET_WIRE_GEOMETRY_VERIFIED"]
    assert target["evidence"]["source"]["registered_port_id"] == "12"
    assert target["evidence"]["source"]["source_ids"] == ["review"]

    approved["ports"][0]["outward_direction"] = [-1, 0, 0]
    library.write_text(json.dumps({"symbols": [approved]}), encoding="utf-8")
    assert discover_project_symbol_ports("project", [_page()], rows, config=config) == []
