from __future__ import annotations

from typing import Any


_COMPETING_CONTACT_REASONS = {
    "competing_physical_port_instances",
    "competing_physical_port_identities",
}


def terminal_block_overlap_wording(rule_id: str, evidence: dict[str, Any]) -> dict[str, str]:
    """Describe a coincident contact only when both witnessed ports are terminal blocks."""
    if rule_id != "R-SUPERWORKS-CONFLICT":
        return {}
    reasons = evidence.get("reason_codes") or evidence.get("resolution_reason_codes")
    if not isinstance(reasons, list) or not any(
        isinstance(reason, str) and reason in _COMPETING_CONTACT_REASONS for reason in reasons
    ):
        return {}

    pair_evidence = _record(evidence.get("pair_evidence"))
    # Pair-backed findings keep their primary witness here. Standalone
    # recognition conflicts store the observation directly in issue evidence.
    source = _record(pair_evidence.get("superworks")) or evidence
    for side in ("left", "right"):
        endpoint = _record(source.get(side))
        port_records = endpoint.get("ports")
        witnesses = endpoint.get("competing_ports")
        if not isinstance(port_records, list) or not isinstance(witnesses, list):
            continue
        ports = {port["port_id"]: port for port in port_records
                 if isinstance(port, dict) and isinstance(port.get("port_id"), str)}
        for witness in witnesses:
            witness = _record(witness)
            left_id, right_id = witness.get("left_symbol"), witness.get("right_symbol")
            if not isinstance(left_id, str) or not isinstance(right_id, str) or left_id == right_id:
                continue
            left_port, right_port = witness.get("left"), witness.get("right")
            if not isinstance(left_port, str) or not isinstance(right_port, str):
                continue
            left, right = ports.get(left_port, {}), ports.get(right_port, {})
            if (left.get("category") != "端子" or right.get("category") != "端子"
                    or left.get("symbol_id") != left_id or right.get("symbol_id") != right_id):
                continue

            title = "端子块在该接点重叠，端子编号归属待确认"
            labels = f"{_label_evidence(left, '一个端子块')}，{_label_evidence(right, '另一个端子块')}。"
            return {
                "title": title,
                "summary": labels,
                "explanation": f"{title}。{labels}",
                "recommended_action": "在图纸定位处核对两个端子块各自的编号和实际接线。",
            }
    return {}


def _record(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _label_evidence(port: dict[str, Any], fallback: str) -> str:
    _, _, instance = port["symbol_id"].rpartition(":")
    block = f"端子块 {instance} 的" if instance.startswith("/") else f"{fallback}的"
    validation = _record(port.get("validation"))
    identity = port.get("endpoint_identity")
    if (identity and validation.get("handle_resolved") is True
            and validation.get("reciprocal_ok") is True and validation.get("stale_suspect") is False):
        return f"{block}互指编号为 {identity}"
    if not identity and validation.get("handle_resolved") is False:
        return f"{block}编号标签未绑定"
    return f"{block}编号标签待核对"
