from copy import deepcopy

import pytest

from dwg_audit.audit.recognition_coordinator import SharedRecognitionContext, finalize_evidence
from dwg_audit.audit.rules import build_issues
from dwg_audit.audit.superworks_extractor import supersede_legacy_duplicates_of_sw
from dwg_audit.audit.table_extractor import extract_table_pairs
from dwg_audit.audit.terminal_identity import backplate_identity, reconcile_backplate_identities
from dwg_audit.domain.models import Pair
from dwg_audit.utils.config import DEFAULT_CONFIG
from test_table_extractor import _make_sheet, _make_text


def bundle(slot=42, *, file="F1", sheet="S1", owner="OWNER", layer="0", endpoint="7UD1"):
    page = _make_sheet(sheet_id=sheet, audit_area_bbox=(0, 0, 300, 260))
    page.file_id, page.sheet_category, page.sheet_title = file, "背板接线图", "7n REAR WIRING"
    texts = [_make_text(f"{sheet}-HEADER", 120, 230, "ABC305", source_block_name="SHARED-DEFINITION")]
    texts[0].layer = layer
    if slot is not None:
        texts.append(_make_text(f"{sheet}-SLOT", 107.5, 230, str(slot), source_block_name="SHARED-DEFINITION"))
        texts[-1].layer = layer
    for row in range(5, 8):
        texts.extend([_make_text(f"{sheet}-PIN{row}", 116, 250-row*5, f"{row:02d}",
                                 source_block_name="SHARED-DEFINITION"),
                      _make_text(f"{sheet}-END{row}", 100, 250-row*5,
                                 endpoint if row == 5 else f"7UD{row}")])
    for text in texts:
        text.file_id, text.sheet_id = file, sheet
        text.handle = f"{owner}:VIRTUAL:{text.text_id}" if text.source_block_name else text.text_id
    pairs, _ = extract_table_pairs(texts, [], [], [page], DEFAULT_CONFIG)
    assert len(pairs) == 3
    return page, texts, pairs


def native(table, *, slot=42, independent=True, pair_id="NATIVE"):
    return Pair(pair_id, None, table.sheet_id, table.file_id, None,
        f"7n{slot}05", table.right_value, .999, "pass", "native proposal", [], "high",
        {"component_submode": "superworks_connect_line_port", "native_resolution_state": "RESOLVED",
         "independent_pin_verification": independent, "component_port_text_id": table.left_text_id,
         "superworks": {"symbol_handle": "OWNER", "instance_path": "/OWNER", "port_id": pair_id,
                        "port_number": f"{slot}05", "part_id": "PART"}},
        left_text_id="BODY", right_text_id=table.right_text_id, pair_kind="component_mapping")


def finish(pairs, texts):
    context = SharedRecognitionContext.create(texts)
    reconcile_backplate_identities(pairs, context)
    return finalize_evidence(pairs, context)


@pytest.mark.parametrize("layer", ["0", "CH", "CONNECTOR-LABELS"])
def test_visible_layer_choice_does_not_change_engineering_identity(layer):
    page, texts, pairs = bundle(layer=layer)
    finish(pairs, texts)
    assert pairs[0].left_value == "7n4205"
    assert pairs[0].evidence["recognition_state"] == "RESOLVED"
    assert backplate_identity(pairs[0])["scope"] == "project"


@pytest.mark.parametrize("slot", [None, 42])
def test_shared_definition_does_not_allow_rows_from_another_insert(slot):
    page, texts, pairs = bundle(slot)
    for text in texts:
        if "-PIN" in text.text_id:
            text.handle = text.handle.replace("OWNER:", "OTHER:")
    assert extract_table_pairs(texts, [], [], [page], DEFAULT_CONFIG)[0] == []


@pytest.mark.parametrize("slot", [None, 42])
def test_nested_sibling_inserts_do_not_share_a_parent_owner(slot):
    page, texts, pairs = bundle(slot)
    for text in texts:
        if text.source_block_name:
            sibling = "B" if "-PIN" in text.text_id else "A"
            text.handle = f"ROOT:VIRTUAL:{sibling}:VIRTUAL:{text.text_id}"
    assert extract_table_pairs(texts, [], [], [page], DEFAULT_CONFIG)[0] == []


def test_missing_module_keeps_local_connection_and_location_without_global_merge():
    pages, all_texts, all_pairs = [], [], []
    for index, end in enumerate(("7UD1", "7UD9")):
        page, texts, pairs = bundle(None, file=f"F{index}", sheet=f"S{index}", endpoint=end)
        for pair in pairs:
            pair.pair_id = f"{index}-{pair.pair_id}"
        pages.append(page)
        all_texts.extend(texts)
        all_pairs.extend(pairs)
    finish(all_pairs, all_texts)
    assert len(all_pairs) == 6
    assert {pair.right_value for pair in all_pairs} >= {"7UD1", "7UD9"}
    assert all(pair.status == "review" and pair.left_text_id and pair.right_text_id for pair in all_pairs)
    assert all(pair.evidence["local_relation_state"] == "RESOLVED" for pair in all_pairs)
    issues = build_issues(all_pairs, [], pages, DEFAULT_CONFIG)
    assert not any(issue.rule_id == "R-CROSS-PAGE-CONFLICT" for issue in issues)
    gaps = [issue for issue in issues if issue.rule_id == "R-TERMINAL-IDENTITY"]
    assert len(gaps) == 2
    assert {pid for issue in gaps for pid in issue.evidence["identity_pair_ids"]} == {p.pair_id for p in all_pairs}
    assert all(issue.evidence_refs and issue.evidence_refs[0]["point"] for issue in gaps)


def test_complete_same_port_with_different_cross_page_destinations_is_still_an_error():
    pages, all_texts, all_pairs = [], [], []
    for index, end in enumerate(("7UD1", "7UD9")):
        page, texts, pairs = bundle(42, file=f"F{index}", sheet=f"S{index}", endpoint=end)
        # Extractors in production share an ID factory across pages.
        for pair in pairs:
            pair.pair_id = f"{index}-{pair.pair_id}"
        pages.append(page)
        all_texts.extend(texts)
        all_pairs.extend(pairs)
    finish(all_pairs, all_texts)
    conflicts = [i for i in build_issues(all_pairs, [], pages, DEFAULT_CONFIG)
                 if i.rule_id == "R-CROSS-PAGE-CONFLICT"]
    assert len(conflicts) == 1
    assert conflicts[0].severity == "critical"
    assert set(conflicts[0].evidence["conflicting_values"]) == {"7UD1", "7UD9"}


def test_independent_native_pin_can_complete_module_identity():
    page, texts, pairs = bundle(None)
    observed = native(pairs[0])
    finish([*pairs, observed], texts)
    assert pairs[0].left_value == "7n4205"
    assert pairs[0].evidence["terminal_identity"]["authority"] == "native_physical_pin"
    assert pairs[0].status == "pass"


@pytest.mark.parametrize("damage", ["other_file", "other_page", "other_owner", "other_pin", "same_value_other_text", "proposal_only"])
def test_partial_agreement_cannot_complete_a_missing_module(damage):
    page, texts, pairs = bundle(None)
    observed = native(pairs[0])
    if damage == "other_file":
        observed.file_id = "OTHER"
    elif damage == "other_page":
        observed.sheet_id = "OTHER"
    elif damage == "other_owner":
        observed.evidence["superworks"].update(symbol_handle="OTHER", instance_path="/OTHER")
    elif damage == "other_pin":
        observed.evidence["component_port_text_id"] = "ANOTHER-PIN"
    elif damage == "same_value_other_text":
        observed.right_text_id = "ANOTHER-DESTINATION"
    else:
        observed.evidence["independent_pin_verification"] = False
    finish([*pairs, observed], texts)
    assert pairs[0].status == "review"
    assert pairs[0].evidence["terminal_identity"]["state"] == "INCOMPLETE"
    assert "plugin_instance" in pairs[0].evidence["terminal_identity"]["missing_fields"]


@pytest.mark.parametrize("reverse", [False, True])
def test_competing_native_identities_are_retained_independent_of_order(reverse):
    page, texts, pairs = bundle(None)
    observed = [native(pairs[0], slot=42, pair_id="A"), native(pairs[0], slot=43, pair_id="B")]
    if reverse:
        observed.reverse()
    finish([*pairs, *observed], texts)
    assert pairs[0].left_value == "7n/ABC305-5"
    assert all(pair.status == "review" for pair in [pairs[0], *observed])
    assert {pair.left_value for pair in observed} == {"7n4205", "7n4305"}
    assert all(pair.evidence.get("terminal_identity_conflicts") for pair in [pairs[0], *observed])


def test_disagreeing_reliable_identity_is_not_overwritten_by_higher_score():
    page, texts, pairs = bundle(42)
    observed = native(pairs[0], slot=43)
    finish([*pairs, observed], texts)
    assert pairs[0].left_value == "7n4205"
    assert observed.left_value == "7n4305"
    assert pairs[0].status == observed.status == "review"
    assert any(i.rule_id == "R-TERMINAL-IDENTITY" for i in build_issues([*pairs, observed], [], [page], DEFAULT_CONFIG))


@pytest.mark.parametrize("damage", ["missing_text", "invalid_sequence", "pair_value_mismatch"])
def test_incomplete_local_relation_cannot_be_admitted_by_a_complete_address(damage):
    page, texts, pairs = bundle(42)
    table = pairs[0]
    mapping = table.evidence["table_mapping"]
    if damage == "missing_text":
        mapping["right_text_id"] = None
    elif damage == "invalid_sequence":
        mapping["row_number_sequence_valid"] = False
    else:
        table.right_value = "UNRELATED"
    finish(pairs, texts)
    assert table.status == "review"
    assert table.evidence["recognition_state"] != "RESOLVED"
    assert "local_relation" in table.evidence["terminal_identity"]["missing_fields"]


def test_native_proposal_cannot_suppress_v1_or_retire_it_before_verification():
    page, texts, pairs = bundle(42)
    observed = native(pairs[0], independent=False)
    context = SharedRecognitionContext.create(texts)
    context.accept_native([observed], [])
    assert context.pair_ids("V1").admit(page, observed.left_value, observed.right_value,
        observed.left_text_id, observed.right_text_id, kind="component_mapping")
    result, ledger = supersede_legacy_duplicates_of_sw([pairs[0], observed], [])
    assert not ledger
    assert all(pair.status == "pass" for pair in result)
    finalize_evidence([observed], context)
    assert observed.status == "review"


def test_repeated_pin_labels_do_not_become_an_authoritative_global_address():
    page, texts, _ = bundle(42)
    duplicate = deepcopy(next(text for text in texts if text.text_id.endswith("PIN5")))
    duplicate.text_id, duplicate.handle = "DUPLICATE-PIN", "OWNER:VIRTUAL:DUPLICATE-PIN"
    texts.append(duplicate)
    pairs, _ = extract_table_pairs(texts, [], [], [page], DEFAULT_CONFIG)
    finish(pairs, texts)
    pin5 = next(pair for pair in pairs if pair.right_value == "7UD1")
    assert pin5.status == "review"
    assert not pin5.evidence["table_mapping"]["pin_number_unique_in_section"]


def test_reordering_same_model_modules_does_not_change_cross_page_identity():
    pages, all_texts, all_pairs = [], [], []
    for view in range(2):
        page, texts, _ = bundle(42, file=f"F{view}", sheet=f"S{view}-A", endpoint="7UD1")
        _, other, _ = bundle(43, file=f"F{view}", sheet=f"S{view}-B", endpoint="7UD2")
        for group, shift in ((texts, view * 100), (other, (1-view) * 100)):
            for text in group:
                text.sheet_id = page.sheet_id
                text.insert_x += shift
                text.bbox_min_x += shift
                text.bbox_max_x += shift
        texts.extend(other)
        pairs, _ = extract_table_pairs(texts, [], [], [page], DEFAULT_CONFIG)
        assert len(pairs) == 6
        for pair in pairs:
            pair.pair_id = f"{view}-{pair.pair_id}"
        pages.append(page)
        all_texts.extend(texts)
        all_pairs.extend(pairs)
    finish(all_pairs, all_texts)
    assert all(pair.status == "pass" for pair in all_pairs)
    assert not any(issue.rule_id == "R-CROSS-PAGE-CONFLICT"
                   for issue in build_issues(all_pairs, [], pages, DEFAULT_CONFIG))


def test_zero_padded_module_addresses_share_one_engineering_conflict_key():
    first = Pair("A", None, "S1", "F1", None, "7n0505", "7UD1", .99, "pass", "wire")
    second = Pair("B", None, "S2", "F2", None, "7n505", "7UD9", .99, "pass", "wire")
    pages = [_make_sheet(sheet_id="S1"), _make_sheet(sheet_id="S2")]
    assert any(issue.rule_id == "R-CROSS-PAGE-CONFLICT"
               for issue in build_issues([first, second], [], pages, DEFAULT_CONFIG))
