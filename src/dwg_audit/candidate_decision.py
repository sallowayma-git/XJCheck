"""Selective decisions about physical candidate ports, never electrical unions.

First require a current lead witness. A geometry expert and a text expert
independently challenge the two assignments. Only a completed project audit
can release the observation from the desktop's manual queue.
"""
from __future__ import annotations

from collections import Counter
import logging
import math

from dwg_audit import terminal_lead_ranker

VERSION = "physical-contact-v1"
TEXT_MARGIN = 1.0


def _clears_margin(value, threshold):
    return type(value) in (int, float) and math.isfinite(value) and value >= threshold


def _decision(status, reason, **extra):
    return dict(version=VERSION, status=status, reason=reason, **extra,
                electrical_union_eligible=False, human_confirmed=False, training_eligible=False)


def _text_check(item, peer):
    ranking = item.get("label_ranking") or {}
    handle = peer.get("pin_text_handle") if peer.get("category") == "装置端子" else peer.get("label_handle")
    if ranking.get("status") in ("no_reference", "missing_target", "tied"):
        return "text_" + ranking["status"]
    if (not handle or ranking.get("subject") != "peer" or ranking.get("native_handle") != handle
            or ranking.get("symbol_display") or ranking.get("local_pin")
            or not ranking.get("model") or not ranking.get("native")):
        return "text_unverified"
    if ranking.get("status") == "single_reference" and ranking.get("size") == 1:
        return "single"
    if (ranking.get("status") != "ranked" or ranking.get("agrees") is not True
            or ranking.get("top_handle") != handle or ranking.get("top") != ranking["native"]
            or ranking.get("native_rank") != 1 or ranking.get("size", 0) < 2):
        return "text_different"
    if not _clears_margin(ranking.get("margin"), TEXT_MARGIN):
        return "text_uncertain"
    return "agrees"


def assess(item, layout, model):
    trace = item.get("lead_trace") or {}
    if trace.get("status") != "verified":
        return _decision("review", trace.get("reason") or "trace_unavailable")
    binding = item["pin_binding"]
    peer = trace["peer"]
    scope = item["file_id"], item["sheet_id"]
    if (not item.get("in_audit_scope") or item.get("electrical_union_eligible") is not False
            or trace.get("electrical_union_eligible") is not False or not trace.get("path")
            or not peer.get("identity") or not peer.get("port_id") or not binding.get("local_number")
            or binding.get("insert_handle") != item.get("insert_handle")
            or peer.get("insert_handle") == binding.get("insert_handle")):
        return _decision("review", "trace_unavailable")
    start = trace["departure"]
    segment = trace["path"][-1]["segment"]
    # Measure the ray on the actual last LINE. The expected marker (which
    # may be offset by roundoff) is consulted only after building the field.
    if trace.get("arrival_side") not in (0, 1):
        return _decision("review", "trace_unavailable")
    sign = 1 if trace["arrival_side"] else -1
    vector = sign * (segment[2] - segment[0]), sign * (segment[3] - segment[1])
    field = layout.field(scope, start, vector)
    lead = terminal_lead_ranker.compare_lead(model, field, peer["port_id"])
    text = _text_check(item, peer)
    details = dict(scope=trace["scope"], lead=lead, text=text)
    if lead["status"] not in ("agrees", "single"):
        return _decision("review", "lead_" + lead["status"], **details)
    if text not in ("agrees", "single"):
        return _decision("review", text, **details)
    if trace.get("witness_handle") and (lead["status"] != "agrees" or text != "agrees"):
        return _decision("review", "expert_unverified", **details)
    if trace.get("open_references"):
        return _decision("review", "open_references", **details)
    return _decision("supported", "awaiting_audit", **details)


def assess_candidates(artifacts, coverage):
    cases = [p for p in coverage.ports if p.get("coverage_status") == "candidate"]
    if not cases:
        return dict(version=VERSION, candidates=0, supported=0, ranked=0)
    try:
        model = terminal_lead_ranker.bundled_model()
    except Exception:
        logging.getLogger(__name__).warning("Lead expert unavailable", exc_info=True)
        model = None
    try:
        layout = terminal_lead_ranker.LeadLayout(getattr(artifacts.superworks, "ports", ()))
    except Exception:
        logging.getLogger(__name__).warning("Candidate review retained", exc_info=True)
        layout = None
    decisions = []
    for item in cases:
        try:
            result = assess(item, layout, model) if layout is not None else _decision("review", "trace_unavailable")
        except (TypeError, KeyError, ValueError, IndexError, ArithmeticError, AttributeError):
            logging.getLogger(__name__).warning("Invalid lead evidence for %s", item.get("port_id"), exc_info=True)
            result = _decision("review", "trace_unavailable")
        item["candidate_decision"] = result
        decisions.append(result)
    # A single possible peer needs no neural comparison. Count actual scores,
    # including uncertain/disagreeing results, independently of local support.
    ranked = sum(bool(d.get("lead", {}).get("version")) for d in decisions)
    return dict(version=VERSION, lead_version=model["version"] if model else None, ranked=ranked,
                candidates=len(cases), supported=sum(d["status"] == "supported" for d in decisions),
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
            or trace.get("status") != "verified" or trace.get("scope") not in ("internal_lead", "component_pin")
            or decision.get("scope") != trace["scope"] or decision.get("electrical_union_eligible") is not False
            or decision.get("training_eligible") is not False or decision.get("human_confirmed") is not False):
        return _decision("review", "trace_unavailable")
    if trace.get("open_references"):
        return _decision("review", "open_references")
    lead = decision.get("lead") or {}
    peer = trace["peer"]
    if (lead.get("status") not in ("agrees", "single")
            or (lead["status"] == "agrees" and (lead.get("top_id") != peer["port_id"]
                or not lead.get("version") or lead.get("size", 0) < 2
                or not _clears_margin(lead.get("margin"), terminal_lead_ranker.MIN_MARGIN)))
            or (lead["status"] == "single" and lead.get("size") != 1)
            or (trace.get("witness_handle") and (not trace.get("strip_pointer")
                or lead["status"] != "agrees" or decision.get("text") != "agrees"))
            or decision.get("text") not in ("agrees", "single") or _text_check(item, peer) != decision["text"]):
        return _decision("review", "expert_unverified")
    meta = run.get("metadata") or {}
    if (not source or run.get("status") != "completed" or meta.get("include_audit") is not True
            or meta.get("analysis_status") != "COMPLETE" or meta.get("clean_conclusion_allowed") is not True
            or meta.get("incomplete_page_count") or issues is None or len(issues) != run.get("issue_count")):
        return dict(decision, status="review", reason="audit_incomplete")
    blocked = [i.get("issue_id") for i in issues if _touches_issue(item, i)]
    if blocked:
        return dict(decision, status="review", reason="audit_conflict", issue_ids=blocked)
    return dict(decision, status="automatic", reason="lead_verified")
