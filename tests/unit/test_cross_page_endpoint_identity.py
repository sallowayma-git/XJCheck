from copy import deepcopy

import pytest

from dwg_audit.audit.rules import build_issues
from dwg_audit.domain.models import Pair


CONFIG = {"rules": {"enable": ["R-CROSS-PAGE-CONFLICT"]}}


def _schematic() -> Pair:
    return Pair(
        "PL", None, "S1", "F1", None, "F1-2", "17", 0.97, "pass", "",
        evidence={
            "source": "component_mapping",
            "component_submode": "inline_two_port_component",
            "mapping_mode": "schematic_inline_two_port",
            "electrical_union_eligible": False,
            "internal_connectivity_inferred": False,
            "component_body": "F1",
            "component_port": "2",
            "component_body_text_id": "T1",
            "component_port_text_id": "T2",
            "component_block_handle": "I1",
            "logical_endpoint": "F1-2",
            "external_endpoint": "17",
            "external_endpoint_text_id": "T3",
        },
        left_text_id="T2",
        right_text_id="T3",
        pair_kind="component_mapping",
    )


def _wiring(pair_id: str, value: str, sheet: str) -> Pair:
    return Pair(
        pair_id, None, sheet, sheet, None, "F1-2", value, 0.99, "pass", "",
        evidence={
            "source": "component_mapping",
            "component_submode": "inline_two_port_component",
            "mapping_mode": "accessory_backplate_inline_two_port",
            "electrical_union_eligible": False,
            "internal_connectivity_inferred": False,
            "component_body": "F1",
            "component_port": "2",
            "component_body_text_id": "W1",
            "component_port_text_id": "W2",
            "component_block_handle": "I2",
            "logical_endpoint": "F1-2",
            "external_endpoint": value,
            "external_endpoint_text_id": "W3",
        },
        left_text_id="W2",
        right_text_id="W3",
        pair_kind="component_mapping",
    )


def _native_route(value: str, swapped: bool = False) -> Pair:
    device_pin = {
        "category": "装置端子",
        "value": value,
        "candidate_values": [value],
        "text_id": "T3",
        "pin_text_id": "T3",
        "label_text_id": "T4",
        "pin_handle": "H3",
        "label_handle": "H4",
        "port_ids": ["native-port-1"],
        "wire_touched": True,
        "validation": {"handle_resolved": True, "reciprocal_ok": True, "stale_suspect": False},
    }
    component_pin = {
        "identity_source": "symb2_text_slot",
        "value": "F1-2",
        "text_id": "T2",
        "pin_text_id": "T2",
        "label_text_id": "T1",
        "symbol_handle": "I1",
        "port_number": "2",
    }
    left, right = (component_pin, device_pin) if swapped else (device_pin, component_pin)
    return Pair(
        "PN", None, "S1", "F1", None, left["value"], right["value"], 0.50, "review", "",
        evidence={
            "source": "superworks",
            "superworks": {"source": "superworks", "left": left, "right": right},
            "recognition_state": "AMBIGUOUS",
            "electrical_union_eligible": False,
            "sw_wire_route": {
                "source_kind": "LOGGEN",
                "wire_handle": "H5",
                "wire_confirmed": True,
                "review_reasons": ["pin_identity_symb2_text_slot"],
            },
        },
        left_text_id=left["text_id"],
        right_text_id=right["text_id"],
        pair_kind="wire_component_mapping",
    )


def _cross_page_issues(*pairs: Pair) -> list:
    return [
        issue for issue in build_issues(list(pairs), [], [], CONFIG)
        if issue.rule_id == "R-CROSS-PAGE-CONFLICT"
    ]


@pytest.mark.parametrize("swapped", [False, True])
def test_native_device_pin_grounds_schematic_alias_without_changing_pairs(swapped: bool) -> None:
    pairs = [_schematic(), _wiring("PW", "DEV-42", "S2"), _native_route("DEV-42", swapped)]
    original = deepcopy(pairs)

    assert _cross_page_issues(*pairs) == []
    assert pairs == original


@pytest.mark.parametrize("mismatch", [
    "absent", "other_file", "other_component", "other_component_pin_text",
    "other_device_pin_text", "wire_unverified", "pin_ambiguous",
])
def test_unverified_device_pin_alias_remains_locatable(mismatch: str) -> None:
    witness = _native_route("DEV-17")
    if mismatch == "other_file":
        witness.file_id = "F9"
    elif mismatch == "other_component":
        witness.evidence["superworks"]["right"]["symbol_handle"] = "I9"
    elif mismatch == "other_component_pin_text":
        witness.right_text_id = "T9"
        witness.evidence["superworks"]["right"].update(text_id="T9", pin_text_id="T9")
    elif mismatch == "other_device_pin_text":
        witness.left_text_id = "T9"
        witness.evidence["superworks"]["left"].update(text_id="T9", pin_text_id="T9")
    elif mismatch == "wire_unverified":
        witness.evidence["sw_wire_route"]["wire_confirmed"] = False
    elif mismatch == "pin_ambiguous":
        witness.evidence["superworks"]["left"]["candidate_values"].append("OTHER-42")
    candidates = [] if mismatch == "absent" else [witness]

    issue, = _cross_page_issues(_schematic(), _wiring("PW", "DEV-17", "S2"), *candidates)

    assert issue.severity == "review"
    assert {ref["pair_id"] for ref in issue.evidence_refs} == {"PL", "PW"}
    assert issue.evidence["unresolved_endpoint_pair_ids"] == ["PL", "PW"]


def test_two_verified_witnesses_disagreeing_on_a_local_pin_stay_in_review() -> None:
    first = _native_route("DEV-17")
    second = _native_route("OTHER-17")
    second.pair_id = "PN2"

    issue, = _cross_page_issues(_schematic(), _wiring("PW", "DEV-17", "S2"), first, second)

    assert issue.severity == "review"
    assert {ref["pair_id"] for ref in issue.evidence_refs} == {"PL", "PW"}
    assert "endpoint_identity_witnesses" not in issue.evidence


def test_verified_alias_does_not_hide_different_destination_with_matching_digits() -> None:
    issue, = _cross_page_issues(_schematic(), _wiring("PW", "DEV-17", "S2"), _native_route("OTHER-17"))

    assert issue.evidence["one_to_many_classification"] == "conflict"
    assert issue.evidence["conflicting_values"] == ["DEV-17", "OTHER-17"]
    assert issue.evidence["endpoint_identity_witnesses"] == {"PL": "PN"}


@pytest.mark.parametrize("bound", [False, True])
def test_mixed_group_keeps_conflict_between_comparable_destinations(bound: bool) -> None:
    witnesses = [_native_route("DEV-42")] if bound else []
    issue, = _cross_page_issues(
        _schematic(), _wiring("PW1", "DEV-42", "S2"), _wiring("PW2", "OTHER-17", "S3"),
        *witnesses,
    )

    assert issue.evidence["one_to_many_classification"] == "conflict"
    assert issue.evidence["conflicting_values"] == ["DEV-42", "OTHER-17"]
    assert {ref["pair_id"] for ref in issue.evidence_refs} == {"PL", "PW1", "PW2"}
