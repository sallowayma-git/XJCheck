"""Selective decisions about physical candidate ports, never electrical unions.

Exact traces require visible reciprocal text and a completed project audit.
Only unresolved leads consult the direction model. An offset remains a gap.
"""
from __future__ import annotations

from collections import Counter
import logging
import math
import time

from dwg_audit import terminal_lead_ranker
from dwg_audit.terminal_label_ranker import WINDOW_LIMIT, verify_peer_labels
from dwg_audit.audit.native_pin_binding import EXACT

VERSION = "physical-contact-v2"


def _clears_margin(value, threshold):
    return type(value) in (int, float) and math.isfinite(value) and value >= threshold


def _decision(status, reason, **extra):
    return dict(version=VERSION, status=status, reason=reason, **extra,
                electrical_union_eligible=False, human_confirmed=False, training_eligible=False)


def _text_check(item, peer):
    ranking = item.get("label_ranking") or {}
    handle = peer.get("pin_text_handle") if peer.get("category") == "装置端子" else peer.get("label_handle")
    if ranking.get("status") in ("no_reference", "missing_target"):
        return "text_" + ranking["status"]
    if (not handle or ranking.get("subject") != "peer" or ranking.get("native_handle") != handle
            or ranking.get("status") != "verified_reference" or not ranking.get("native")
            or ranking.get("local_pin") or ranking.get("symbol_display")):
        return "text_unverified"
    distance, height = ranking.get("distance"), ranking.get("height")
    if (not _clears_margin(distance, 0) or not _clears_margin(height, 0) or not height
            or distance > WINDOW_LIMIT * height):
        return "text_missing_target"
    return "verified"


def _valid_trace(item, trace):
    binding = item["pin_binding"]
    peer = trace["peer"]
    path = trace["path"]
    side = trace.get("arrival_side")
    if (not item.get("in_audit_scope") or item.get("electrical_union_eligible") is not False
            or trace.get("electrical_union_eligible") is not False or not path or side not in (0, 1)
            or not peer.get("identity") or not peer.get("port_id") or not binding.get("local_number")
            or binding.get("insert_handle") != item.get("insert_handle")
            or peer.get("insert_handle") == binding.get("insert_handle")
            or any(step["handle"] not in trace["wire_handles"] or len(step["segment"]) != 4
                   or not all(map(math.isfinite, step["segment"])) for step in path)):
        return False
    if trace.get("witness_handle") and not (trace.get("strip_pointer") and trace.get("witness_sheet")):
        return False
    end = path[-1]["segment"][2 * side:2 * side + 2]
    distance = math.dist(end, peer["point"])
    if trace["status"] == "verified":
        return trace.get("scope") != "physical_lead" and not trace.get("gap") and distance <= EXACT
    if trace.get("scope") == "physical_lead" and (peer.get("category") != "端子" or trace.get("reference") != "local"):
        return False
    gap = trace.get("gap") or {}
    length = gap.get("marker_length")
    return (trace["status"] == "offset" and _clears_margin(length, 0)
            and EXACT < distance <= .015 * length and gap.get("unique") is True
            and gap.get("endpoint") == end and gap.get("marker") == peer["point"]
            and gap.get("distance") == round(distance, 6) and gap.get("registered") == peer["identity"]
            and gap.get("declared_id") == peer["port_id"] and len(path) == 1
            and trace.get("record_id") and trace.get("source_handle")
            and trace["wire_handles"] == [gap.get("wire_handle")])


def _confident(lead, peer):
    return (lead.get("status") == "agrees" and lead.get("top_id") == peer["port_id"]
            and lead.get("version") and lead.get("size", 0) >= 2
            and _clears_margin(lead.get("margin"), terminal_lead_ranker.MIN_MARGIN))


def _direction(item, layout, model, start, end, expected=None):
    if layout is None:
        return dict(status="unavailable")
    scope = item["file_id"], item["sheet_id"]
    field = layout.field(scope, start, (end[0] - start[0], end[1] - start[1]))
    lead = terminal_lead_ranker.compare_lead(model, field, expected)
    if lead.get("top_id"):
        lead["suggestion"] = getattr(layout, "names", {}).get((scope, lead["top_id"]))
    return lead


def assess(item, layout, model):
    trace = item.get("lead_trace") or {}
    if trace.get("open_references"):
        return _decision("review", "open_references")
    if trace.get("status") not in ("verified", "offset"):
        details = {}
        if trace.get("ray"):
            details["lead"] = _direction(item, layout, model, *trace["ray"])
        return _decision("review", trace.get("reason") or "trace_unavailable", **details)
    if not _valid_trace(item, trace):
        return _decision("review", "trace_unavailable")
    peer = trace["peer"]
    text = _text_check(item, peer)
    details = dict(scope=trace["scope"], text=text)
    if text != "verified":
        return _decision("review", text, **details)
    if trace["status"] == "offset":
        lead = _direction(item, layout, model, trace["departure"], trace["gap"]["endpoint"], peer["port_id"])
        details["lead"] = lead
        if not _confident(lead, peer):
            return _decision("review", "peer_gap", **details)
    return _decision("supported", "awaiting_audit", **details)


def assess_candidates(artifacts, coverage):
    cases = [p for p in coverage.ports if p.get("coverage_status") == "candidate"]
    if cases:
        verify_peer_labels(artifacts, cases)
    layout = model = None
    if any((t.get("status") == "offset" or t.get("ray")) and not t.get("open_references")
           for t in (p.get("lead_trace") or {} for p in cases)):
        try:
            model = terminal_lead_ranker.bundled_model()
            layout = terminal_lead_ranker.LeadLayout(artifacts.superworks.ports)
        except Exception:
            logging.getLogger(__name__).warning("Lead expert unavailable", exc_info=True)
    decisions = []
    elapsed = 0.
    for item in cases:
        start = time.perf_counter()
        try:
            result = assess(item, layout, model)
        except (TypeError, KeyError, ValueError, IndexError, ArithmeticError, AttributeError):
            logging.getLogger(__name__).warning("Invalid lead evidence for %s", item.get("port_id"), exc_info=True)
            result = _decision("review", "trace_unavailable")
        if result.get("lead", {}).get("version"):
            elapsed += time.perf_counter() - start
        item["candidate_decision"] = result
        decisions.append(result)
    ranked = sum(bool(d.get("lead", {}).get("version")) for d in decisions)
    return dict(version=VERSION, lead_version=model["version"] if model and layout else None, ranked=ranked,
                elapsed_ms=round(1000 * elapsed, 3), candidates=len(cases),
                supported=sum(d["status"] == "supported" for d in decisions),
                reasons=dict(sorted(Counter(d["reason"] for d in decisions).items())))


def _touches_issue(item, issue):
    """Use identifiers to veto a decision, never to merge two endpoints."""
    binding = item["pin_binding"]
    trace = item["lead_trace"]
    peer = trace["peer"]
    names = {peer["identity"], (binding.get("component") or {}).get("identity")} - {None, ""}
    ids = {p["id"] for p in item["native_evidence"]["pairs"]}
    sheets = {item["sheet_id"]}
    if pointer := trace.get("strip_pointer"):
        sheets.add(pointer["sheet_id"])
        ids.update(pointer["pair_ids"])
        names.add(pointer["name"])
    net = binding.get("net") or {}
    if net:
        check = net["comparison"]
        names.update(net["paths"])
        ids.update([check["view_pair_id"], *check["row_pair_ids"]])
        sheets.update([check["view_sheet_id"], check["row_sheet_id"]])
    for check in binding.get("peer_cross_checks", ()):
        ids.update(check.get(k) for k in ("pair_id", "local_pair_id") if check.get(k))
        sheets.add(check["sheet_id"])
    evidence = issue.get("evidence") or {}
    references = [issue, evidence, *(issue.get("locations") or []), *(issue.get("evidence_refs") or [])]
    if ids.intersection(issue.get("related_pair_ids") or ()):
        return True
    if any(v in names for v in issue.get("values") or () if isinstance(v, str)):
        return True
    # A project-level warning without any anchor cannot be ruled out.
    if not issue.get("sheet_ids") and not any(r.get("sheet_id") or r.get("file_id") for r in references):
        return True
    located = set()
    locations = [binding["point"], peer["point"]]
    for step in trace["path"]:
        locations.extend([step["segment"][:2], step["segment"][2:]])
    for ref in references:
        if any(ref.get(k) in ids for k in ("pair_id", "primary_pair_id")):
            return True
        if any(ref.get(k) in names for k in ("left_value", "right_value", "value")):
            return True
        if ref.get("sheet_id") in sheets or ref.get("file_id") == item["file_id"]:
            if ref.get("wire_handle") in trace["wire_handles"] or ref.get("insert_handle") in (
                    binding["insert_handle"], peer["insert_handle"]):
                return True
            if ref.get("left_value") and ref.get("right_value"):
                located.add(ref.get("sheet_id") or item["sheet_id"])
            if ref.get("sheet_id") == item["sheet_id"] or ref.get("file_id") == item["file_id"]:
                for key in ("point", "peer_point", "line_start", "line_end", "left_point", "right_point"):
                    point = ref.get(key)
                    if (isinstance(point, (list, tuple)) and len(point) == 2
                            and all(isinstance(v, (float, int)) for v in point)
                            and any(math.dist(point, p) <= .001 for p in locations)):
                        return True
    # Only use a page-wide veto for warnings whose endpoints cannot be located.
    affected = set(issue.get("sheet_ids") or ())
    affected.update(r.get("sheet_id") for r in references if r.get("sheet_id"))
    if any(r.get("file_id") == item["file_id"] for r in references):
        affected.add(item["sheet_id"])
    return bool((affected - located) & sheets)


def finalize(item, run, issues, source):
    """Enforce the audit boundary on import, including legacy and partial runs."""
    decision = item.get("candidate_decision") or {}
    if decision.get("status") == "review" and decision.get("version") == VERSION:
        return decision
    trace = item.get("lead_trace") or {}
    if (decision.get("version") != VERSION or decision.get("status") != "supported"
            or trace.get("status") not in ("verified", "offset") or trace.get("scope") not in ("internal_lead", "component_pin", "physical_lead")
            or decision.get("scope") != trace["scope"] or decision.get("electrical_union_eligible") is not False
            or decision.get("training_eligible") is not False or decision.get("human_confirmed") is not False):
        return _decision("review", "trace_unavailable")
    if trace.get("open_references"):
        return _decision("review", "open_references")
    try:
        if (not _valid_trace(item, trace) or decision.get("text") != "verified"
                or _text_check(item, trace["peer"]) != "verified"
                or trace["status"] == "offset" and not _confident(decision.get("lead") or {}, trace["peer"])):
            return _decision("review", "expert_unverified")
    except (TypeError, ValueError, KeyError, IndexError, AttributeError, ArithmeticError):
        return _decision("review", "trace_unavailable")
    meta = run.get("metadata") or {}
    if (not source or run.get("status") != "completed" or meta.get("include_audit") is not True
            or meta.get("analysis_status") != "COMPLETE" or meta.get("clean_conclusion_allowed") is not True
            or meta.get("incomplete_page_count") or issues is None or len(issues) != run.get("issue_count")):
        return dict(decision, status="review", reason="audit_incomplete")
    blocked = [i.get("issue_id") for i in issues if _touches_issue(item, i)]
    if blocked:
        return dict(decision, status="review", reason="audit_conflict", issue_ids=blocked)
    return dict(decision, status="automatic", reason="lead_verified")
