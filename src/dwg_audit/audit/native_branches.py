"""Comparison evidence for explicitly drawn SuperWORKS pin branches."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from dwg_audit.audit.terminal_identity import audit_endpoint_value, native_pin_is_verified, parse_device_port
from dwg_audit.domain.models import Pair


def _endpoint_key(value: str | None) -> str:
    return re.sub(r"[\s\u3000]+", "", str(value or "")).upper()


def _native_connection_anchor(pair: Pair) -> tuple[str, ...] | None:
    evidence = pair.evidence or {}
    native = evidence.get("superworks") or {}
    if (
        pair.pair_kind != "component_mapping"
        or pair.status != "pass"
        or type(pair.confidence) not in (int, float)
        or not 0.95 <= pair.confidence <= 1
        or evidence.get("component_submode") != "superworks_connect_line_port"
        or evidence.get("structured_source") != "component_mapping"
        or evidence.get("electrical_union_eligible") is not False
        or evidence.get("recognition_state") not in (None, "RESOLVED")
        or not native_pin_is_verified(pair)
        or evidence.get("logical_endpoint") != pair.left_value
        or evidence.get("external_endpoint") != pair.right_value
        or evidence.get("external_endpoint_split") != pair.right_value
        or evidence.get("component_body_text_id") != pair.left_text_id
        or native.get("label_text_id") != pair.left_text_id
        or evidence.get("external_endpoint_text_id") != pair.right_text_id
        or native.get("connection_text_id") != pair.right_text_id
        or native.get("source") != "superworks"
        or native.get("connect_line_geometry_unique") is not True
        or native.get("port_number") != evidence.get("component_port")
        or native.get("connect_line_id") not in (evidence.get("supporting_line_ids") or ())
    ):
        return None
    anchors = (
        pair.file_id, pair.sheet_id, pair.left_text_id, pair.right_text_id,
        native.get("part_id"), native.get("instance_path"), native.get("symbol_handle"),
        native.get("port_id"), native.get("label_handle"), native.get("connection_handle"),
        native.get("connect_line_handle"), native.get("connect_line_id"),
    )
    if all(isinstance(anchor, str) and anchor.strip() for anchor in anchors):
        return anchors
    return None


def is_verified_native_reciprocal_branch(
    incoming: list[Pair],
    all_pairs: Iterable[Pair],
    shared_value: str,
    *,
    authoritative_table: Callable[[list[Pair]], bool],
    schematic_net: Callable[[Pair, set[str]], bool | None] | None = None,
) -> bool:
    """Require one verified pin's original comma text to close every incoming claim.

    This adjudicates the cardinality warning only. Each incoming port remains
    distinct and the branch establishes no new electrical union.
    """
    shared = _endpoint_key(shared_value)
    if not shared or len(incoming) < 2:
        return False
    incoming_keys = {_endpoint_key(audit_endpoint_value(pair, "left")) for pair in incoming}
    if "" in incoming_keys or shared in incoming_keys or len(incoming_keys) != len(incoming):
        return False
    if any(
        _endpoint_key(audit_endpoint_value(pair, "right")) != shared
        or (not _native_connection_anchor(pair)
            and (pair.status != "pass" or not authoritative_table([pair])))
        for pair in incoming
    ):
        return False

    outgoing = [
        pair for pair in all_pairs
        if pair.status != "discard" and pair.right_value
        and _endpoint_key(audit_endpoint_value(pair, "left")) == shared
    ]
    native_outgoing = [
        pair for pair in outgoing
        if (pair.evidence or {}).get("component_submode") == "superworks_connect_line_port"
    ]
    if not is_verified_native_branch(native_outgoing, incoming_keys):
        return False
    branch_scope = native_outgoing[0].file_id, native_outgoing[0].sheet_id
    # A component label alone has local scope. A numbered backplate row
    # can anchor the engineering address across different drawing views.
    if not any((pair.file_id, pair.sheet_id) == branch_scope for pair in incoming) and not (
        parse_device_port(shared_value) and all(
            (pair.evidence or {}).get("physical_identity_binding", {}).get("destination_group")
            for pair in native_outgoing
        )
    ):
        return False
    for pair in outgoing:
        if _endpoint_key(audit_endpoint_value(pair, "right")) in incoming_keys:
            continue
        if (pair.file_id, pair.sheet_id) != branch_scope:
            verdict = schematic_net(pair, incoming_keys) if schematic_net is not None else None
            if verdict is True or (verdict is None and _is_schematic_plugin_continuation(pair, pair.evidence or {})):
                continue
        return False
    return True


def _is_schematic_plugin_continuation(pair: Pair, evidence: dict) -> bool:
    """Recognize a schematic wire between two pins of one drawn plugin."""
    sw = evidence.get("superworks") or {}
    left, right = sw.get("left") or {}, sw.get("right") or {}
    first, second = parse_device_port(pair.left_value), parse_device_port(pair.right_value)
    return bool(
        pair.pair_kind == "wire_component_mapping"
        and evidence.get("source") == "superworks"
        and evidence.get("ordinary_pair_eligible") is False
        and (evidence.get("view_scope") or {}).get("view") == "schematic"
        and sw.get("line_group_origin") == "metadata_wire_reference"
        and first and second and first != second
        and (first["device"], first["plugin"]) == (second["device"], second["plugin"])
        and left.get("label_handle") and left["label_handle"] == right.get("label_handle")
        and left.get("symbol_handle") != right.get("symbol_handle")
        and all(end.get("category") == "装置端子" and end.get("symbol_handle") and end.get("wire_touched") is True
                and end.get("validation", {}).get("reciprocal_ok") is True for end in (left, right))
        and left.get("value") == pair.left_value and right.get("value") == pair.right_value
    )


def is_verified_native_branch(outgoing: list[Pair], expected: set[str] | None = None) -> bool:
    if len(outgoing) < 2:
        return False
    anchors = {_native_connection_anchor(pair) for pair in outgoing}
    if None in anchors or len(anchors) != 1:
        return False
    raw_labels = [(pair.evidence or {}).get("external_endpoint_raw") for pair in outgoing]
    label = raw_labels[0]
    if not isinstance(label, str) or any(raw != label for raw in raw_labels[1:]):
        return False
    raw_keys = [_endpoint_key(token) for token in re.split(r"[,，]", label)]
    branch_keys = {_endpoint_key(audit_endpoint_value(pair, "right")) for pair in outgoing}
    left_keys = {_endpoint_key(audit_endpoint_value(pair, "left")) for pair in outgoing}
    return (
        len(left_keys) == 1 and "" not in left_keys | branch_keys
        and not left_keys.intersection(branch_keys)
        and len(raw_keys) == len(branch_keys) == len(outgoing)
        and set(raw_keys) == branch_keys
        and (expected is None or expected == branch_keys)
    )
