from copy import deepcopy

import pytest

from dwg_audit.audit.recognition_coordinator import SharedRecognitionContext, finalize_evidence
from dwg_audit.audit.rules import build_issues
from dwg_audit.audit.table_extractor import extract_table_pairs
from dwg_audit.audit.terminal_identity import reconcile_backplate_identities
from dwg_audit.domain.models import Pair
from dwg_audit.utils.config import DEFAULT_CONFIG
from test_table_extractor import _make_diagonal_line, _make_sheet, _make_text


def _backplate_text(text_id, x, y, value, owner="OWNER"):
    text = _make_text(text_id, x, y, value, source_block_name="SHARED-DEFINITION" if owner else None)
    if owner:
        text.handle = f"{owner}:VIRTUAL:{text_id}"
    text.dxf_visible = True
    return text


def _panel(name, *, top=100, bottom=65, owner="OWNER"):
    corners = [(50, top), (80, top), (80, bottom), (50, bottom)]
    edges = []
    for index, (start, end) in enumerate(zip(corners, corners[1:] + corners[:1])):
        line = _make_diagonal_line(f"{name}{index}", *start, *end)
        line.handle = f"{owner}:VIRTUAL:{name}:{index}"
        line.source_entity_type = "LWPOLYLINE"
        edges.append(line)
    return edges


def _native(printed_slot="11-12", proposed_slot=12):
    title = _backplate_text("TITLE", 64, 96.25, "NKR-302")
    slot = _backplate_text("SLOT", 51.25, 96.25, printed_slot)
    pin = _backplate_text("PIN", 51.25, 91.25, "01")
    dest = _backplate_text("DEST", 45, 91, "7UD1", owner=None)
    body = _backplate_text("BODY", 63, 107, "7n", owner=None)
    lead = _make_diagonal_line("CONNECT", 50, 92.5, 49, 92.5)
    pair = Pair("NATIVE", None, "S1", "F1", None, f"7n{proposed_slot}01", "7UD1", .99, "pass", "", [], "high",
                {"component_submode": "superworks_connect_line_port", "native_resolution_state": "AMBIGUOUS",
                 "pin_resolution_method": "termpoint_number_fallback", "superworks": {
                     "symbol_handle": "OWNER", "instance_path": "/OWNER", "port_number": f"{proposed_slot}01",
                     "label_handle": body.handle, "label_text_id": body.text_id, "connection_handle": dest.handle,
                     "connect_line_id": lead.line_id, "connect_line_handle": lead.handle,
                     "connect_line_geometry_unique": True,
                     "physical_marker": {
                         "marker_handle": "MARKER", "port_number_unique": True,
                         "marker_endpoints": [[49.5, 92.5], [50.5, 92.5]], "contact_tolerance": .6,
                         "nearest_rejected": {"reason": "same_value_distinct_text", "handle": "RAW-PIN",
                                              "x": pin.insert_x, "y": pin.insert_y, "normalized": "01"},
                         "label_anchor": [49, 92.5],
                     }}},
                left_text_id=body.text_id, right_text_id=dest.text_id, pair_kind="component_mapping")
    return pair, [title, slot, pin, dest, body], [*_panel("UPPER"), lead]


@pytest.mark.parametrize("printed_slot,proposed_slot", [("1", 1), ("11-12", 11), ("11-12", 12)])
def test_native_printed_slot_and_marker_require_a_local_visible_pin(printed_slot, proposed_slot):
    pair, texts, lines = _native(printed_slot, proposed_slot)
    context = SharedRecognitionContext.create(texts, lines=lines)
    finalize_evidence(reconcile_backplate_identities([pair], context), context)
    assert pair.status == "pass"
    witness = pair.evidence["physical_pin_witness"]
    assert witness["marker_handle"] == "MARKER"
    assert witness["pin_handle"] == "OWNER:VIRTUAL:PIN"
    assert witness["printed_slot_choices"] == printed_slot.split("-")


@pytest.mark.parametrize("damage", ["missing_slot", "other_slot", "hidden_slot", "hidden_pin",
                                   "definition_sibling", "duplicate_pin", "other_leader", "open_panel",
                                   "marker_not_unique", "marker_elsewhere", "unbound_label"])
def test_native_panel_witness_does_not_approve_missing_or_ambiguous_geometry(damage):
    pair, texts, lines = _native()
    if damage == "missing_slot":
        texts.pop(1)
    elif damage == "other_slot":
        texts[1].normalized_text = "13"
    elif damage == "hidden_slot":
        texts[1].dxf_visible = False
    elif damage == "hidden_pin":
        texts[2].dxf_visible = False
    elif damage == "definition_sibling":
        texts[2].handle = "OTHER:VIRTUAL:PIN"
    elif damage == "duplicate_pin":
        texts.append(_backplate_text("DUPLICATE", 76.25, 90, "01"))
    elif damage == "other_leader":
        lines[-1].handle = "ANOTHER"
    elif damage == "open_panel":
        lines.pop(0)
    elif damage == "marker_not_unique":
        pair.evidence["superworks"]["physical_marker"]["port_number_unique"] = False
    elif damage == "marker_elsewhere":
        pair.evidence["superworks"]["physical_marker"]["marker_endpoints"] = [[50, 111], [51, 111]]
    else:
        pair.evidence["superworks"]["physical_marker"]["label_anchor"] = [48, 92.5]
    context = SharedRecognitionContext.create(texts, lines=lines)
    finalize_evidence(reconcile_backplate_identities([pair], context), context)
    assert pair.status == "review"
    assert "physical_pin_witness" not in pair.evidence


def test_vertical_panels_with_the_same_pin_numbers_get_their_own_explicit_slots():
    sheet = _make_sheet()
    sheet.sheet_category, sheet.sheet_title = "背板接线图", "7n REAR WIRING"
    texts = []
    for prefix, slot, height in (("UPPER", "6", 100), ("LOWER", "C", 60)):
        texts.extend([_backplate_text(f"{prefix}-TITLE", 64, height-3.75, "交流插件"),
                      _backplate_text(f"{prefix}-SLOT", 51.25, height-3.75, slot)])
        for pin in range(1, 4):
            row_x, row_y = 51.25, height - 3.75 - pin * 5
            texts.extend([_backplate_text(f"{prefix}-PIN{pin}", row_x, row_y, f"{pin:02}"),
                          _backplate_text(f"{prefix}-DEST{pin}", 45, row_y, f"{slot}UD{pin}", owner=None)])
    lines = [*_panel("UPPER"), *_panel("LOWER", top=60, bottom=25)]
    pairs, _ = extract_table_pairs(texts, lines, [], [sheet], DEFAULT_CONFIG)
    context = SharedRecognitionContext.create(texts, lines=lines)
    finalize_evidence(reconcile_backplate_identities(pairs, context), context)
    assert {(pair.left_value, pair.right_value, pair.status) for pair in pairs} == {
        (f"7n{slot}{pin:02}", f"{slot}UD{pin}", "pass") for slot in ("6", "C") for pin in range(1, 4)
    }


def test_native_assignments_with_distinct_panel_evidence_keep_a_true_cross_page_conflict():
    first, first_texts, first_lines = _native()
    second = deepcopy(first)
    second.pair_id, second.file_id, second.sheet_id, second.right_value = "SECOND", "F2", "S2", "7UD9"
    second_texts, second_lines = deepcopy(first_texts), deepcopy(first_lines)
    for item in [*second_texts, *second_lines]:
        item.file_id, item.sheet_id = "F2", "S2"
    second_texts[3].normalized_text = "7UD9"
    pages = [_make_sheet(sheet_id=sheet_id) for sheet_id in ("S1", "S2")]
    pages[1].file_id = "F2"
    for page in pages:
        page.sheet_category = "背板接线图"
    context = SharedRecognitionContext.create(first_texts + second_texts, lines=first_lines + second_lines)
    pairs = finalize_evidence(reconcile_backplate_identities([first, second], context), context)
    conflicts = [issue for issue in build_issues(pairs, [], pages, DEFAULT_CONFIG)
                 if issue.rule_id == "R-CROSS-PAGE-CONFLICT"]
    assert len(conflicts) == 1
    assert conflicts[0].severity == "critical"
    assert set(conflicts[0].evidence["conflicting_values"]) == {"7UD1", "7UD9"}
