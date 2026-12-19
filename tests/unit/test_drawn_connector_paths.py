from dataclasses import replace
import json
import re
from types import SimpleNamespace

import ezdxf
import pytest

from dwg_audit.audit.drawn_connector_paths import extract_drawn_connector_paths
from dwg_audit.audit.rules import build_issues
from dwg_audit.audit.terminal_identity import audit_endpoint_value, global_identity_eligible
from dwg_audit.domain.models import Pair
from dwg_audit.extract.cad_extract import _extract_graphic_entity, _layer_visibility_by_name
from dwg_audit.extract.primitive_normalizer import normalize_document_primitives
from dwg_audit.utils.ids import IdFactory
from test_superworks_extractor import page


def _add_drawing(doc, *, scenario="accepted", translate=0.0, scale=1.0):
    model = doc.modelspace()

    def point(x, y):
        return translate + scale*x, scale*y

    def text(x, y, value):
        return model.add_text(value, dxfattribs={"insert": point(x, y), "height": scale})

    def line(a, b, layer="0"):
        return model.add_line(point(*a), point(*b), dxfattribs={"layer": layer})

    for y, title in ((0, "XA7"), (20, "XB8")):
        text(-6, y, title)
        for index, x in enumerate(range(0, 28, 6), 1):
            model.add_circle(point(x, y), 2*scale)
            if scenario != "unowned_circle" or (index, y) != (5, 20):
                text(x-0.35, y-0.25, str(index))
    if scenario == "ambiguous_title":
        text(-6, 20, "XB9")
    first = line((26.02 if scenario == "missed_contact" else 26, 0), (34, 0))
    corner_height = 15 if scenario == "different_destination" else 20
    middle = line((34.02 if scenario == "gap" else 34, 0), (34, corner_height),
                  "BORDER" if scenario == "frame_layer" else "mixed-wire")
    last_endpoint = (20, 20) if scenario == "different_row" else (26, 20)
    if scenario == "different_destination":
        line((34, corner_height), (18, corner_height))
        last = line((18, corner_height), (18, 18))
    else:
        last = line((34, 20), last_endpoint)
    duplicate = line((26, 20), (29, 20.1 if scenario == "askew_duplicate" else 20))
    duplicate_handle = duplicate.dxf.handle
    if scenario == "closed_frame":
        model.add_lwpolyline([point(*p) for p in ((26, 0), (34, 0), (34, 20), (26, 20))], close=True)
    if scenario == "branch":
        line((34, 10), (40, 10))
    if scenario == "branch_on_duplicate":
        line((29, 20), (29, 25))
    if scenario == "hidden":
        doc.layers.get("mixed-wire").off()
    if scenario in {"different_row", "different_destination"}:
        model.delete_entity(duplicate)
    return [first.dxf.handle, middle.dxf.handle, last.dxf.handle], duplicate_handle


def _extract(doc, dots=(), *, sheet=None, witnesses=(), owner_texts=()):
    sheet = sheet or replace(page(), route_target="ComponentDiagramExtractor")
    visibility = _layer_visibility_by_name(doc)
    ids = {kind: IdFactory(kind) for kind in ("L", "T", "B", "P")}
    lines = []
    texts = []
    for entity in doc.modelspace():
        _extract_graphic_entity(entity, sheet=sheet, numeric_pattern=re.compile(r"\d+"),
            text_ids=ids["T"], line_ids=ids["L"], block_ids=ids["B"], polyline_ids=ids["P"],
            sheet_texts=texts, sheet_lines=lines, sheet_blocks=[], sheet_polylines=[], layer_visibility_by_name=visibility)
    primitives = normalize_document_primitives(
        doc, sheet_id=sheet.sheet_id, file_id=sheet.file_id, reader_backend="ezdxf", reader_version=None)
    texts.extend(replace(texts[0], **owner) for owner in owner_texts)
    groups, pairs = [], list(witnesses)
    extract_drawn_connector_paths([sheet], texts, lines, primitives, dots, groups, pairs)
    return groups, pairs[len(witnesses):]


def _document():
    doc = ezdxf.new()
    doc.layers.new("mixed-wire")
    doc.layers.new("BORDER")
    return doc


def test_separate_connector_drawings_keep_local_physical_evidence():
    doc = _document()
    expected = [_add_drawing(doc), _add_drawing(doc, translate=110.0, scale=0.4)]
    groups, pairs = _extract(doc)
    assert len(groups) == len(pairs) == 2
    assert len({pair.pair_id for pair in pairs}) == 2
    assert len({(pair.left_text_id, pair.right_text_id) for pair in pairs}) == 2
    assert len({tuple(pair.evidence["wire_path"]["start_contact"]["physical_key"]) for pair in pairs}) == 2
    for pair, (handles, duplicate) in zip(pairs, expected, strict=True):
        assert (pair.pair_key, pair.status) == ("XA7-5->XB8-5", "pass")
        assert not global_identity_eligible(pair)
        path = pair.evidence["wire_path"]
        assert [segment["handle"] for segment in path["segments"]] == handles
        assert path["segments"][-1]["duplicate_handles"] == [duplicate]
        assert path["start_contact"]["circle_handle"] != path["end_contact"]["circle_handle"]


@pytest.mark.parametrize("scenario", [
    "unowned_circle", "ambiguous_title", "missed_contact", "gap", "frame_layer",
    "different_row", "askew_duplicate", "closed_frame", "branch", "branch_on_duplicate", "hidden", "junction",
])
def test_unproven_drawn_connector_geometry_remains_unpaired(scenario):
    doc = _document()
    _add_drawing(doc, scenario=scenario)
    dots = [SimpleNamespace(file_id="F1", sheet_id="S1", x=34.0, y=10.0)] if scenario == "junction" else []
    assert _extract(doc, dots) == ([], [])


def _component_document(scenario="accepted", *, duplicate_location=110, strip_prefix="XT"):
    doc = _document()
    model = doc.modelspace()
    frame = doc.blocks.new("SignBlock_1.0")
    frame.add_lwpolyline([(-30, -20), (96, -20), (96, 42), (-30, 42)], close=True)
    model.add_blockref(frame.name, (0, 0))
    shifts = (0,) if duplicate_location is None else (0, duplicate_location)
    for x in shifts:
        _add_drawing(doc, scenario=scenario, translate=x)
        model.add_lwpolyline([(x-9, -5), (x+40, -5), (x+40, 32), (x-9, 32)], close=True)
        for y, index in ((0, 13), (20, 23)):
            for i in range(2):
                model.add_text(f"{strip_prefix}{index+i}", dxfattribs={
                    "height": 1.5, "rotation": 90, "insert": (x+6*i+0.7, y+2.7),
                })
    return doc


def _owner_witnesses(strip_prefix="XT", scope=""):
    owner_text = {"file_id": f"FS{scope}", "sheet_id": f"SS{scope}", "text_id": "owner", "handle": "OWNER",
                  "normalized_text": "2n"}
    witnesses = []
    for connector, number, strip_number in (("XA7", 1, 13), ("XA7", 2, 14), ("XB8", 1, 23), ("XB8", 2, 24)):
        strip = f"{strip_prefix}{strip_number}"
        port = f"2n{connector}-{number}"
        schematic_pin = {"value": port, "label_text_id": "owner", "label_handle": "OWNER",
                         "pin_text_id": "pin", "pin_handle": "PIN", "port_ids": [port], "wire_touched": True,
                         "validation": {"handle_resolved": True, "reciprocal_ok": True, "stale_suspect": False}}
        schematic_strip = {**schematic_pin, "value": strip, "label_text_id": "strip",
                           "label_handle": "STRIP", "port_ids": [strip]}
        witnesses.append(Pair(f"S{scope}-{strip}", None, f"SS{scope}", f"FS{scope}", None, port, strip, 1.0, "pass", "",
            evidence={"source": "superworks", "native_resolution_state": "RESOLVED",
                      "view_scope": {"view": "schematic"},
                      "superworks": {"left": schematic_pin, "right": schematic_strip}},
            pair_kind="wire_component_mapping"))
        witnesses.append(Pair(f"T{scope}-{strip}", None, f"ST{scope}", f"FT{scope}", None, strip, port, 1.0, "pass", "",
            evidence={"source": "superworks", "native_resolution_state": "RESOLVED",
                      "view_scope": {"view": "terminal_strip"},
                      "table_mapping": {"mapping_mode": "terminal_header_table", "logical_endpoint": strip,
                                        "right_value": port, "row_number_sequence_valid": True,
                                        "endpoint_column_authority": "superworks_reciprocal_row_reference"},
                      "superworks": {"row_handle": "ROW", "connection_handle": "CONNECTION",
                                     "validation": {"handle_resolved": True, "reciprocal_ok": True, "header_mismatch": False}}},
            pair_kind="table_mapping"))
    return owner_text, witnesses


def test_drawn_connector_comparison_uses_owned_frames_and_persisted_witnesses():
    sheet = replace(page(), route_target="ComponentDiagramExtractor")
    other = replace(sheet, file_id="F2", sheet_id="S2", sheet_no="2")
    owner_text, witnesses = _owner_witnesses()
    groups, pairs = _extract(_component_document(), sheet=sheet, owner_texts=[owner_text], witnesses=witnesses)
    assert [global_identity_eligible(pair) for pair in pairs] == [True, False]
    assert [audit_endpoint_value(pair, "left") for pair in pairs] == ["2nXA7-5", None]
    assert [audit_endpoint_value(pair, "right") for pair in pairs] == ["2nXB8-5", None]
    other_groups, other_pairs = _extract(_component_document("different_destination"), sheet=other,
                                         owner_texts=[owner_text], witnesses=witnesses)
    assert [global_identity_eligible(pair) for pair in other_pairs] == [True, False]
    assert [audit_endpoint_value(pair, "right") for pair in other_pairs] == ["2nXB8-4", None]

    config = {"rules": {"enable": ["R-CROSS-PAGE-CONFLICT"]}}
    def compare(observations, native=witnesses, pages=(sheet, other)):
        persisted = [replace(pair, evidence=json.loads(json.dumps(pair.evidence))) for pair in observations]
        return build_issues([*native, *persisted], [*groups, *other_groups], list(pages), config)

    assert compare(pairs) == []
    assert compare(pairs + other_pairs, pages=(sheet, replace(other, sheet_no=sheet.sheet_no))) == []
    assert compare(pairs + other_pairs, pages=(sheet, replace(other, sheet_no="01"))) == []
    assert compare(pairs + other_pairs, native=[pair for pair in witnesses if pair.file_id == "FS"]) == []
    [issue] = compare(pairs + other_pairs)
    assert (issue.rule_id, issue.severity) == ("R-CROSS-PAGE-CONFLICT", "critical")
    assert issue.evidence["connector_contact"] == "2nXA7-5"
    assert issue.evidence["conflicting_values"] == ["2nXB8-4", "2nXB8-5"]
    assert {ref["file_id"] for ref in issue.evidence_refs} == {"F1", "F2"}


def test_drawn_connector_project_owner_requires_corroboration_and_a_unique_in_frame_view():
    owner_text, witnesses = _owner_witnesses()
    for doc, native, label in (
        (_component_document(), [pair for pair in witnesses if pair.file_id == "FS"], owner_text),
        (_component_document(), witnesses, {**owner_text, "normalized_text": "3n"}),
        (_component_document(duplicate_location=50), witnesses, owner_text),
    ):
        _, pairs = _extract(doc, owner_texts=[label], witnesses=native)
        assert len(pairs) == 2
        assert all(pair.status == "pass" and not global_identity_eligible(pair) for pair in pairs)


def test_same_connector_designators_do_not_join_distinct_device_instances():
    sheet = replace(page(), route_target="ComponentDiagramExtractor")
    other = replace(sheet, file_id="F2", sheet_id="S2", sheet_no="2")
    owner_text, witnesses = _owner_witnesses()
    other_owner, other_witnesses = _owner_witnesses("XU", "2")
    shared = {"owner_texts": [owner_text, other_owner], "witnesses": [*witnesses, *other_witnesses]}
    groups, [first] = _extract(_component_document(duplicate_location=None), sheet=sheet, **shared)
    other_groups, [second] = _extract(_component_document("different_destination", duplicate_location=None,
                                                          strip_prefix="XU"), sheet=other, **shared)
    assert all(global_identity_eligible(pair) for pair in (first, second))
    assert audit_endpoint_value(first, "left") == audit_endpoint_value(second, "left") == "2nXA7-5"
    assert first.evidence["connector_identity"]["device_owner"] != second.evidence["connector_identity"]["device_owner"]
    issues = build_issues([*shared["witnesses"], first, second], [*groups, *other_groups], [sheet, other],
                          {"rules": {"enable": ["R-CROSS-PAGE-CONFLICT"]}})
    assert issues == []


def _switch_bank(doc, scenario="open", shift=0):
    model = doc.modelspace()
    point = lambda x, y: (shift+x, y)
    line = lambda a, b: model.add_line(point(*a), point(*b)).dxf.handle
    def text(x, y, value, height=1.0, rotation=0):
        return model.add_text(value, dxfattribs={"insert": point(x, y), "height": height,
                                                   "rotation": rotation}).dxf.handle

    model.add_lwpolyline([point(-12, -6), point(26, -6), point(26, 24), point(-12, 24)], close=True)
    text(-6, 0, "XA7")
    for number, x in enumerate((0, 6, 12, 18), 1):
        model.add_circle(point(x, 0), 2)
        text(x-0.35, -0.25, str(number))
    contacts = []
    for number, x in enumerate((0, 6), 1):
        tip = (x-(0.8 if scenario == "smaller_open_gap" else 1.4), 13)
        rail_end = 2.02 if number == 1 and scenario == "moving_gap" else 2
        moving = line((x, rail_end), (x, 9))
        fixed = line((x, 13), (x, 19))
        blade = line((x, 9), tip)
        designator = text(x-0.2, 5, f"K{number}", 1.5, 90)
        # This superscript annotation is deliberately close to the fixed lead.
        text(x-2.6, 14.8, "5" if scenario == "different_bit_weight" else "2", 1.8)
        text(x-1.4, 16.3, str(number-1))
        if number == 1 and scenario == "ambiguous_designator":
            text(x-0.2, 5, "K9", 1.5, 90)
        if number == 1 and scenario == "closed_gap":
            line(tip, (x, 13))
        contacts.append((designator, moving, fixed, blade))
    bus = line((0, 19), (18, 19))
    feed = line((18, 19), (18, 2.02 if scenario == "feed_gap" else 2))
    if scenario == "unknown_tap":
        line((12, 19), (12, 22))
    return contacts, bus, feed


def _switch_document(scenario="open", include_unframed=False):
    doc = _document()
    frame = doc.blocks.new("SignBlock")
    frame.add_lwpolyline([(-20, -10), (30, -10), (30, 30), (-20, 30)], close=True)
    doc.modelspace().add_blockref(frame.name, (0, 0))
    expected = _switch_bank(doc, scenario)
    if include_unframed:
        _switch_bank(doc, shift=56)
    return doc, expected


@pytest.mark.parametrize("scenario", ["open", "different_bit_weight", "smaller_open_gap"])
def test_open_switch_wire_paths_keep_both_sides_local_with_no_pin_number(scenario):
    doc, (contacts, bus, feed) = _switch_document(scenario, include_unframed=True)
    groups, pairs = _extract(doc)
    assert len(groups) == len(pairs) == 6
    in_frame = [pair for pair in pairs if pair.evidence["sheet_frame_owner_handle"]]
    assert {pair.left_value for pair in in_frame} == {"XA7-1", "XA7-2", "XA7-4"}
    by_value = {pair.left_value: pair.evidence["wire_path"] for pair in in_frame}
    designator, moving, fixed, blade = contacts[0]
    for value, role, conductor in (("XA7-1", "moving_contact", [moving]),
                                   ("XA7-4", "fixed_contact", [feed, bus, fixed])):
        path = by_value[value]
        contact = path["end_contact"]
        assert contact["designator"] == "K1"
        assert contact["designator_handle"] == designator
        assert contact["role"] == role and contact["contact_state"] == "open"
        assert contact["pin_number"] is None
        assert contact["blade_handle"] == blade
        assert [segment["handle"] for segment in path["segments"]] == conductor
    assert by_value["XA7-4"]["end_contact"]["fixed_bank_tap_handles"] == [contacts[1][2]]
    assert all(pair.status == "review" and pair.right_value is None and not global_identity_eligible(pair)
               and audit_endpoint_value(pair, "left") is None for pair in pairs)
    persisted = [replace(pair, evidence=json.loads(json.dumps(pair.evidence))) for pair in pairs]
    [issue] = build_issues(persisted, groups, [page()], {"rules": {"enable": ["R-PAIR-MISSING-SIDE",
        "R-PAIR-LOW-CONFIDENCE", "R-CROSS-PAGE-CONFLICT"]}})
    assert (issue.rule_id, issue.severity) == ("R-TERMINAL-IDENTITY", "review")
    assert issue.evidence["missing_identity_fields"] == ["switch_pin_number"]
    assert set(issue.evidence["switch_contact_paths"]) == {pair.pair_id for pair in in_frame}
    assert {ref["left_value"] for ref in issue.evidence_refs} == {"XA7-1", "XA7-2", "XA7-4"}
    locations = issue.evidence["locations"]
    assert {loc["pair_id"] for loc in locations} == {pair.pair_id for pair in in_frame}
    assert all(loc["role"] == "wire" and loc["renderable"] for loc in locations)


@pytest.mark.parametrize("scenario,remaining", [
    ("feed_gap", {"XA7-1", "XA7-2"}), ("unknown_tap", {"XA7-1", "XA7-2"}),
    ("moving_gap", {"XA7-2", "XA7-4"}),
    ("ambiguous_designator", {"XA7-2"}), ("closed_gap", {"XA7-2"}),
])
def test_switch_walk_requires_continuous_unique_route_and_open_contact(scenario, remaining):
    doc, _ = _switch_document(scenario)
    _, pairs = _extract(doc)
    assert {pair.left_value for pair in pairs} == remaining
    assert all(pair.right_value is None for pair in pairs)
