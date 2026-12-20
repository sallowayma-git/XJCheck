"""Route unresolved physical observations without changing any electrical decision."""

CONFLICTS = frozenset({
    "open_references", "conflicting_pairs", "competing_wire_records", "conflicting_references",
    "undeclared_branch", "route_reference_mismatch", "model_conflict",
})
DIAGNOSTICS = ("no_lead", "agree", "unnumbered", "record", "no_record", "unknown")
KNOWN_GAPS = frozenset({
    "no_unique_drawn_lead", "own_marker_unproven", "source_contact_unproven", "peer_contact_unproven",
    "missing_peer_number", "foreign_branch", "direct_proof_missing", "competing_peer_markers",
    "record_number_mismatch", "record_wires_disconnected", "record_wires_missing", "junction_unproven",
    "text_missing_target", "text_no_reference", "text_unverified", "missing_record", "peer_gap",
    "branch_contact_unproven", "strip_pointer_unverified", "multiple_terminals", "competing_edge",
    "unverified_line_style", "audit_incomplete", "expert_unverified",
})


def route(item, visible):
    """Return exactly one (state, category). Human outcomes are applied by the ledger first."""
    decision = item.get("candidate_decision") or {}
    reason = decision.get("reason")
    trace = item.get("lead_trace") or {}
    if reason in ("human_conflict", "human_uncertain", "evidence_changed"):
        return "pending", reason
    if reason == "audit_conflict":
        linked = visible.intersection(decision.get("issue_ids") or ())
        return ("attached", reason) if linked else ("pending", "missing_alert")
    if trace.get("comparison") == "conflict":
        return "pending", "destination_conflict"
    if trace.get("open_references"):
        return "pending", "open_references"
    if reason in CONFLICTS:
        return "pending", reason
    if reason not in KNOWN_GAPS:
        return "diagnostic", "unknown"
    if len(item.get("wire_contacts") or ()) != 1:
        return "diagnostic", "no_lead"
    cad = trace.get("cad") or {}
    drawn = trace.get("geometry") or {}
    native = item.get("native_evidence") or {}
    proof = native.get("internal_proof")
    # Do not dismiss a contradictory or ambiguous destination even on an internal wire.
    if (proof and proof["link_id"] in native["internal_links"] and not native.get("pairs")
            and not (item.get("pin_binding") or {}).get("branch_review")
            and all(p.get("port_id") == proof["port_id"]
                    for p in [*cad.get("terminals", ()), *drawn.get("terminals", ())])):
        return "excluded", "device_internal"
    if trace.get("comparison") == "agree":
        return "diagnostic", "agree"
    if drawn.get("direct_pin"):
        return "diagnostic", "unnumbered"
    if cad.get("terminals"):
        return "diagnostic", "record"
    return "diagnostic", "no_record"


def destinations(points):
    return "、".join(p.get("identity") or f"针脚 {p.get('local_number') or '未编号'}" for p in points)


def explain(item, category):
    trace = item.get("lead_trace") or {}
    decision = item.get("candidate_decision") or {}
    drawn = destinations((trace.get("geometry") or {}).get("terminals", ()))
    declared = destinations((trace.get("cad") or {}).get("terminals", ()))
    position = drawn or declared or (trace.get("peer") or {}).get("identity") or "本端针脚"
    if category == "destination_conflict":
        return f"图面走到 {drawn or '未编号接点'}，记录为 {declared or '未注明去向'}。"
    if category == "open_references":
        refs = "、".join(f"{r.get('sheet_id', '')} {r.get('name') or r.get('row') or ''}".strip()
                        for r in trace.get("open_references", ()))
        return f"图面指向 {position}，端子表 {refs} 的引用未闭合。"
    if category == "model_conflict":
        return f"模型指向 {decision['lead']['suggestion']}，记录为 {declared}。"
    return {
        "conflicting_pairs": f"引线指向 {position}，配对记录与该接线不符。",
        "competing_wire_records": f"引线指向 {position}，多条原生记录争用同一导线。",
        "conflicting_references": f"本页指向 {position}，跨页引用对接线归属有分歧。",
        "undeclared_branch": f"图面在 {position} 处另有分支，原生记录未列出。",
        "route_reference_mismatch": f"记录指向 {declared or position}，图面路径未经过该针脚。",
        "human_conflict": f"{position} 的接线证据与已有人工判断冲突。",
        "human_uncertain": f"{position} 已标为存疑，原有证据未能消除疑问。",
        "missing_alert": f"{position} 被全局审计否决，但对应告警不可见。",
        "audit_conflict": "此项关联接线告警，尚未核实。",
        "device_internal": "SW 记录证明该针脚属于同装置的内部元件，已从覆盖率中排除。",
        "no_lead": "针脚上没有唯一引线。",
        "agree": f"图面和记录均指向 {position}，核实依据仍不完整。",
        "unnumbered": "引线直达无编号针脚，无法确定对端编号。",
        "record": f"记录指向 {declared}，图面路径未能证实。",
        "no_record": "未找到可定位对端的原生记录。",
        "unknown": "未知形态，保留原始证据。",
    }.get(category, "")
