"""Desktop physical inventory and append-only reviews, independent from electrical claims."""
from __future__ import annotations

import hashlib
import json
import math
import os
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from dwg_audit.desktop import machine_prelabels
from dwg_audit.domain.coverage_queue import DIAGNOSTICS, explain, route
from dwg_audit.domain.issue_layers import USER_VISIBLE_RULE_IDS
from dwg_audit.prelabel_schema import observed_item


ACTIONS = ("confirm", "reject", "correct", "duplicate", "uncertain")
CONTACTS = ("confirmed", "rejected", "uncertain")
CANDIDATE_FILTERS = ("candidate_pending", "candidate_automatic", "candidate_human", "candidate_all",
                     "candidate_attached", "candidate_diagnostic", "candidate_excluded",
                     *("candidate_diag_" + key for key in DIAGNOSTICS))

SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage_items (
    run_id TEXT NOT NULL, item_id TEXT NOT NULL, file_id TEXT NOT NULL, sheet_id TEXT NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL, source_sha256 TEXT, evidence_hash TEXT NOT NULL,
    payload TEXT NOT NULL, replay TEXT, PRIMARY KEY (run_id, item_id)
);
CREATE INDEX IF NOT EXISTS coverage_sheet ON coverage_items(run_id, sheet_id, kind);
CREATE TABLE IF NOT EXISTS coverage_reviews (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, project_key TEXT NOT NULL, evidence_hash TEXT NOT NULL,
    alternative_id TEXT, alternative_hash TEXT, action TEXT NOT NULL, decision TEXT NOT NULL,
    evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS coverage_history ON coverage_reviews(project_key, evidence_hash, seq);
CREATE INDEX IF NOT EXISTS coverage_latest_item ON coverage_reviews(project_key, json_extract(evidence,'$.item_id'), seq);
"""


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def project_key(project):
    root = Path(project.get("project_root") or project["run"]["input_root"]).resolve()
    return _hash([project["run"]["project_id"], os.path.normcase(str(root))])


def replace_inventory(conn, project):
    # History and preview requests do not load the extraction/model stack.
    from dwg_audit.candidate_decision import finalize

    run = project["run"]
    conn.execute("DELETE FROM coverage_items WHERE run_id=?", (run["run_id"],))

    def records():
        for item in project.get("coverage", ()):
            kind = item["kind"]
            if kind not in ("port", "wire"):
                continue
            if item["project_id"] != run["project_id"]:
                raise ValueError("Coverage report belongs to a different project")
            source = project.get("source_hashes", {}).get(item["file_id"])
            data = {**item, "item_id": item[f"{kind}_id"]}
            if kind == "port" and item["coverage_status"] == "candidate":
                data["candidate_decision"] = finalize(data, run, project.get("issues"), source)
            payload = _json(data)
            # Without a drawing fingerprint, only the original run may reuse this label.
            evidence = _json(observed_item(data)) if kind == "port" else payload
            fingerprint = _hash([source or run["run_id"], evidence])
            yield (run["run_id"], item[f"{kind}_id"], item["file_id"], item["sheet_id"],
                   kind, item["coverage_status"], source, fingerprint, payload)

    conn.executemany("""INSERT INTO coverage_items
        (run_id,item_id,file_id,sheet_id,kind,status,source_sha256,evidence_hash,payload)
        VALUES (?,?,?,?,?,?,?,?,?)""", records())
    if project.get("project_root") or run.get("input_root"):
        _replay(conn, run["run_id"], project_key(project))


# A changed alternative invalidates a correction too. Never fall back to an older
# decision when the newest one was withdrawn or has a stale target.
_CURRENT = """
FROM coverage_items i
LEFT JOIN coverage_reviews r ON r.seq=(
    SELECT seq FROM coverage_reviews
    WHERE project_key=? AND json_extract(evidence,'$.item_id')=i.item_id ORDER BY seq DESC LIMIT 1
) AND r.action!='undo' AND CASE WHEN r.seq=json_extract(i.replay,'$.seq')
    THEN json_array_length(i.replay,'$.changes')=0
    ELSE r.evidence_hash=i.evidence_hash AND (r.alternative_id IS NULL OR EXISTS(
        SELECT 1 FROM coverage_items a WHERE a.run_id=i.run_id AND a.item_id=r.alternative_id
        AND a.evidence_hash=r.alternative_hash
    )) END
WHERE i.run_id=?
"""


def _item(row):
    return {**json.loads(row["payload"]), "decision": json.loads(row["decision"]) if row["decision"] else None}


def _targets(conn, run_id, item, search=None):
    """Rank only nearby observed endpoints on this drawing, never infer connections."""
    query = """SELECT payload FROM coverage_items WHERE run_id=? AND sheet_id=? AND file_id=? AND kind=?"""
    params = [run_id, item["sheet_id"], item["file_id"], "port" if item["kind"] == "wire" else "wire"]
    if search:
        query += " AND instr(lower(payload),lower(?))>0"
        params.append(search.strip())
    candidates = []
    for row in conn.execute(query, params):
        target = observed_item(json.loads(row["payload"]))
        distances = [math.dist(p, q) for p in item["coordinates"] for q in target["coordinates"]]
        if distances:
            candidates.append((min(distances), target["item_id"], target))
    return sorted(candidates)


def _option(distance, item):
    name = item.get("handle") or " / ".join(map(str, item.get("endpoint_aliases", [])))
    if not name:
        name = f'{item.get("instance_path", "")} · {item.get("marker_handle", "")}'
    return dict(item_id=item["item_id"], label=str(name), coordinates=item["coordinates"],
                kind=item["kind"], distance=round(distance, 4))


def _snapshot(data, targets):
    """Evidence as presented, separately from the observation used for supervised features."""
    trace = data.get("lead_trace") or {}
    decision = data.get("candidate_decision") or {}
    drawing = trace.get("geometry") or {}
    record = trace.get("cad") or {}
    handles = set(drawing.get("wire_handles", ())) | set(record.get("wire_handles", ()))
    handles.update(trace.get("wire_handles", ()))
    handles.update(h.get("wire_handle") for h in data.get("wire_contacts", ()))
    geometry = [{"item_id": t["item_id"], "handle": t.get("handle"), "coordinates": t["coordinates"]}
                for _, _, t in targets if t.get("handle") in handles]
    return {
        "local_geometry": {"coordinates": data["coordinates"], "wires": geometry,
                           "path": trace.get("path"), "gap": trace.get("gap"), "ray": trace.get("ray")},
        "candidates": [_option(d, t) for d, _, t in targets[:8]],
        "drawing": drawing, "record": record, "peer": trace.get("peer"),
        "comparison": trace.get("comparison"),
        "references": trace.get("open_references", []),
        "audit": {"reason": decision.get("reason"), "issue_ids": decision.get("issue_ids", [])},
        "network": decision.get("lead"), "native": data.get("native_evidence"),
        "pin_binding": data.get("pin_binding"),
    }


def _changes(old, new):
    fields = {"local_geometry": "局部几何", "candidates": "附近候选", "drawing": "图面去向",
              "record": "原生记录", "peer": "对端", "references": "跨页引用", "audit": "审计依据",
              "native": "原生针脚", "pin_binding": "针脚归属", "comparison": "图面与记录的关系"}
    changes = [name for key, name in fields.items() if old.get(key) != new.get(key)]
    # A score or model version change alone is not a new destination.
    if any((old.get("network") or {}).get(k) != (new.get("network") or {}).get(k)
           for k in ("top_id", "suggestion", "status")):
        changes.append("模型判断")
    return changes


def _replay(conn, run_id, key):
    """Recompute only previously reviewed objects, after all their neighbours are present."""
    latest = conn.execute("""SELECT r.seq,r.evidence,r.alternative_id,i.item_id,i.payload,i.source_sha256
        FROM coverage_reviews r JOIN coverage_items i
        ON i.run_id=? AND i.item_id=json_extract(r.evidence,'$.item_id')
        WHERE r.project_key=? AND r.action!='undo' AND r.seq=(
            SELECT MAX(seq) FROM coverage_reviews WHERE project_key=r.project_key
            AND json_extract(evidence,'$.item_id')=i.item_id)""", (run_id, key))
    for seq, evidence, target_id, item_id, payload, source in latest.fetchall():
        prior = json.loads(evidence)
        if not prior.get("snapshot"):
            continue
        current = json.loads(payload)
        targets = _targets(conn, run_id, current)
        changes = _changes(prior["snapshot"], _snapshot(current, targets))
        if prior["item"] != observed_item(current) and not changes:
            changes.append("端口或引线观测")
        if target_id:
            target = next((t for _, k, t in targets if k == target_id), None)
            previous = prior["alternative"] or next((t for t in prior["alternatives"] if t["item_id"] == target_id), None)
            if target is None or target != previous:
                changes.append("所选接线对象")
        if not source or not prior.get("source_sha256"):
            changes.append("图纸指纹缺失")
        elif prior["source_sha256"] != source and not prior.get("main_question") and not changes:
            changes.append("来源图纸")
        conn.execute("UPDATE coverage_items SET replay=? WHERE run_id=? AND item_id=?",
                     (_json(dict(seq=seq, changes=changes)), run_id, item_id))


def _observed_targets(item, targets):
    """Resolve recorded references across the complete sheet, before limiting UI choices."""
    if item["kind"] == "wire":
        return [t for _, key, t in targets if key in item.get("port_ids", ())]
    matches = []
    for contact in item.get("wire_contacts", ()):
        wire = contact.get("wire_id") or (item.get("native_evidence") or {}).get("wire_id")
        if wire:
            refs = [t for _, key, t in targets if key == wire]
        elif contact.get("wire_handle"):
            refs = [t for distance, _, t in targets if t.get("handle") == contact["wire_handle"] and distance <= 0.02]
        else:
            refs = []
        if len(refs) == 1 and refs[0] not in matches:
            matches.append(refs[0])
    return matches


_CONFLICTS = {
    "audit_conflict", "human_conflict", "conflicting_pairs", "conflicting_references", "open_references",
    "route_reference_mismatch", "undeclared_branch", "human_uncertain", "evidence_changed", "model_conflict",
    "competing_wire_records", "competing_peer_markers", "record_wires_disconnected", "junction_unproven",
}


def _problem(item):
    binding = item.get("pin_binding") or {}
    decision = item.get("candidate_decision") or {}
    reason = decision.get("reason", "trace_unavailable")
    if item.get("decision") and reason != "human_conflict":
        reason = "human_uncertain"
    elif (item.get("lead_trace") or {}).get("comparison") == "conflict":
        # A conflict must not bring non-conflicting members of the same
        # original reason ahead of genuine conflicts in another group.
        reason = "destination_conflict/" + reason
    return item.get("definition") or "", binding.get("local_number") or "", reason


def _priority(item):
    lead = (item.get("candidate_decision") or {}).get("lead") or {}
    comparison = (item.get("lead_trace") or {}).get("comparison")
    if comparison == "conflict" or _problem(item)[2] in _CONFLICTS or lead.get("status") == "different":
        return 0
    return 1 if comparison in ("agree", "geometry") or lead.get("suggestion") else 2


def _problem_page(items, offset, limit):
    # Page by complete problems after filtering. Keep the original item IDs
    # and never persist a group key as evidence or as a review target.
    groups = defaultdict(list)
    for item in sorted(items, key=lambda i: (_priority(i), _problem(i), i["sheet_id"], i["item_id"])):
        groups[_problem(item)].append(item)
    page = list(groups.values())[offset:offset + limit]
    return [i for group in page for i in group], len(groups), [len(group) for group in page]


class CoverageReview:
    def __init__(self, conn, project_id, run_id, labels=None):
        run = conn.execute("SELECT metadata_json FROM runs WHERE project_id=? AND run_id=?",
                           (project_id, run_id)).fetchone()
        if not run:
            raise ValueError("该项目的校验结果已失效，请重新打开项目")
        self.conn = conn
        self.scope = dict(project_id=project_id, run_id=run_id)
        self.metadata = json.loads(run[0])
        self.key = self.metadata.get("coverage_project_key")
        self.run_id = run_id
        self.params = (self.key, run_id)
        self.labels = labels

    def _machine(self):
        if self.labels is None:
            return {}, {"status": "missing"}
        return machine_prelabels.load(self.conn, self.labels, self.scope["project_id"], _CURRENT, self.params)

    def _candidates(self):
        """Project the current task list without writing a single review event."""
        from dwg_audit.domain.coverage_learning import build_learning_export

        events = self._events()
        # Human contact decisions concern the exact pair they selected, which
        # may be a correction. Use the same conflicts as the learning export.
        # Confirming the object alone does not assert any contact.
        opinions = {}
        blocked_wires, blocked_ports = defaultdict(list), defaultdict(list)
        for choice in events:
            item = choice["item"]
            scope = item["file_id"], item["sheet_id"]
            ref = dict(item_id=item["item_id"], kind=item["kind"], action=choice["action"],
                       contact=choice.get("contact"), handle=item.get("handle") or item.get("insert_handle"))
            opinions[choice["event_id"]] = ref
            if choice["action"] == "confirm" and choice.get("contact") in (None, "confirmed"):
                continue
            if item["kind"] == "wire":
                blocked_wires[*scope, item["handle"]].append(ref)
            else:
                for p in item.get("producer_ids", ()):
                    blocked_ports[*scope, p].append(ref)
                for hit in item.get("wire_contacts", ()):
                    if hit.get("wire_handle"):
                        blocked_wires[*scope, hit["wire_handle"]].append(ref)
        disputed = defaultdict(dict)
        if len(events) > 1 and any(e.get("contact") == "confirmed" for e in events):
            for conflict in build_learning_export(events)["contact_conflicts"]:
                key = conflict["port_id"]
                for event_id in conflict["event_ids"]:
                    ref = opinions[event_id]
                    if ref["item_id"] != key:
                        disputed[key][ref["item_id"]] = ref
        rows = self.conn.execute("SELECT i.payload,i.replay,r.decision " + _CURRENT +
                                 " AND i.kind='port' AND i.status='candidate'", self.params)
        states, reasons, counts, overrides = {}, Counter(), Counter(), {}
        problems = set()
        visible = {r["issue_id"] for r in self.conn.execute(
            "SELECT issue_id, rule_id FROM issue_summaries WHERE run_id=?", (self.run_id,))
            if r["rule_id"] in USER_VISIBLE_RULE_IDS}
        diagnostic = Counter()
        attached = Counter()
        for row in rows:
            item = _item(row)
            key = item["item_id"]
            scope = item["file_id"], item["sheet_id"]
            choice = item.get("decision")
            support = item.get("candidate_decision") or {}
            trace = item.get("lead_trace") or {}
            handles = trace.get("wire_handles") or [h.get("wire_handle") for h in item.get("wire_contacts", ())]
            peer = (trace.get("peer") or (item.get("pin_binding") or {}).get("peer") or {}).get("port_id")
            conflicts = disputed.get(key, {})
            if not choice:
                conflicts.update((ref["item_id"], ref) for h in handles
                                 for ref in blocked_wires.get((*scope, h), ()) if ref["item_id"] != key)
                peers = {peer}
                for part in ("geometry", "cad"):
                    peers.update(end.get("port_id") for end in (trace.get(part) or {}).get("terminals", ()))
                conflicts.update((ref["item_id"], ref) for target in peers
                                 for ref in blocked_ports.get((*scope, target), ()) if ref["item_id"] != key)
            category = None
            changes = json.loads(row["replay"])["changes"] if row["replay"] else []
            if conflicts:
                support = dict(support, status="review", reason="human_conflict",
                               conflicting_items=list(conflicts.values()))
                state, category = "pending", "human_conflict"
            elif choice:
                uncertain = choice["action"] == "uncertain" or choice.get("contact") == "uncertain"
                state, category = ("pending", "human_uncertain") if uncertain else ("human", None)
                if uncertain:
                    support = dict(support, status="review", reason=category)
            elif changes:
                state, category = "pending", "evidence_changed"
                support = dict(support, status="review", reason=category, changed=changes)
            elif support.get("status") == "automatic":
                state = "automatic"
                counts["path"] += len(trace["path"]) > 1
                counts["internal"] += support["scope"] == "internal_lead"
            else:
                state, category = route(item, visible)
            if state == "attached":
                links = sorted(visible.intersection(support["issue_ids"]))
                support = dict(support, issue_ids=links)
                attached.update(links)
            if state == "diagnostic":
                diagnostic[category] += 1
            if category:
                reasons[category if category == "human_uncertain" else support.get("reason", "trace_unavailable")] += 1
                description = explain(item, category)
                if changes:
                    description = "、".join(changes) + "已变化，原判断未沿用。" + description
                overrides[key] = dict(support, queue=state, category=category, explanation=description)
                item["candidate_decision"] = overrides[key]
            if state == "pending":
                problems.add(_problem(item))
            if (support.get("lead") or {}).get("version"):
                counts["intervened"] += 1
                counts["solved"] += state == "automatic"
            states[key] = state
            counts[state] += 1
        summary = {name: counts[name] for name in ("pending", "automatic", "human", "diagnostic", "attached", "excluded", "internal", "path")}
        network = dict(intervened=counts["intervened"], solved=counts["solved"],
                       manual=counts["intervened"] - counts["solved"])
        return states, overrides, dict(summary, total=len(states), problems=len(problems),
                                       network=network, reasons=dict(reasons.most_common()), by_issue=dict(attached),
                                       diagnostics={k: diagnostic[k] for k in DIAGNOSTICS})

    def candidate_summary(self):
        return self._candidates()[2]

    def page(self, *, kind=None, sheet_id=None, status_filter=None, decision_filter=None,
             search=None, limit=100, offset=0):
        if not 1 <= limit <= 5000 or offset < 0:
            raise ValueError("Invalid coverage pagination")
        query = _CURRENT
        params = list(self.params)
        labels, machine_summary = self._machine()
        states, overrides, candidate_summary = self._candidates()
        order = "i.sheet_id,i.item_id"
        for column, value in (("i.kind", kind), ("i.sheet_id", sheet_id), ("i.status", status_filter)):
            if value and value != "all":
                query += f" AND {column}=?"
                params.append(value)
        if search and search.strip():
            query += " AND instr(lower(i.payload), lower(?))>0"
            params.append(search.strip())
        if decision_filter in CANDIDATE_FILTERS:
            state = decision_filter.removeprefix("candidate_")
            if state.startswith("diag_"):
                category = state.removeprefix("diag_")
                keys = [k for k, d in overrides.items() if d.get("category") == category]
            elif state == "attached" and search and search.strip() in candidate_summary["by_issue"]:
                keys = [k for k, d in overrides.items() if d.get("queue") == "attached"
                        and search.strip() in d["issue_ids"]]
            else:
                keys = [key for key, value in states.items() if state in (value, "all")]
            query += " AND i.item_id IN (SELECT value FROM json_each(?))"
            params.append(_json(keys))
            order = ("json_extract(i.payload, '$.candidate_decision.reason'),i.sheet_id,"
                     "json_extract(i.payload, '$.lead_trace.gap.distance'),i.item_id")
        elif decision_filter == "ranker_difference":
            query += (" AND (json_extract(i.payload, '$.label_ranking.agrees')=0"
                      " OR json_extract(i.payload, '$.label_ranking.status')='missing_target')")
        elif decision_filter in ("ranker_no_reference", "ranker_tied"):
            query += " AND json_extract(i.payload, '$.label_ranking.status')=?"
            params.append(decision_filter.removeprefix("ranker_"))
        elif decision_filter == "ranker_local_pin":
            query += (" AND json_extract(i.payload, '$.label_ranking.local_pin')=1"
                      " AND json_extract(i.payload, '$.label_ranking.status') IN ('ranked','single_reference','tied')")
        elif decision_filter == "ranker_symbol_display":
            query += (" AND json_extract(i.payload, '$.label_ranking.symbol_display')=1"
                      " AND json_extract(i.payload, '$.label_ranking.status') IN ('ranked','single_reference','symbol_reference','tied')")
        elif decision_filter == "ranker_multi_lead":
            query += (" AND json_extract(i.payload, '$.label_ranking.lead_count')>1"
                      " AND json_extract(i.payload, '$.label_ranking.status')='ranked'")
        elif decision_filter == "ranker_view_changed":
            query += (" AND json_extract(i.payload, '$.label_ranking.view_changed')=1"
                      " AND json_extract(i.payload, '$.label_ranking.status')='ranked'")
        elif decision_filter == "contact_role":
            query += " AND json_extract(i.payload, '$.pin_binding.contact_role.role') IS NOT NULL"
        elif decision_filter in machine_prelabels.FILTERS:
            category = decision_filter.removeprefix("machine_")
            ranks = {key: machine_prelabels.priority(row) for key, row in labels.items()}
            if category in machine_prelabels.VIEWS:
                ranks = {k: rank for k, rank in ranks.items() if labels[k][category]}
            elif category != "pending":
                ranks = {k: rank for k, rank in ranks.items() if machine_prelabels.CATEGORIES[rank] == category}
            query = query.replace("FROM coverage_items i", "FROM coverage_items i JOIN json_each(?) m ON m.key=i.item_id")
            params.insert(0, _json(ranks))
            query += " AND (r.seq IS NULL OR r.action='uncertain')"
            order = "m.value," + order
        elif decision_filter == "pending":
            query += " AND r.seq IS NULL"
        elif decision_filter == "reviewed":
            query += " AND r.seq IS NOT NULL"
        elif decision_filter and decision_filter != "all":
            query += " AND r.action=?"
            params.append(decision_filter)
        total, reviewed = self.conn.execute("SELECT count(*),count(r.seq) " + query, params).fetchone()
        grouped = decision_filter == "candidate_pending"
        sql = "SELECT i.item_id,i.payload,r.decision " + query
        if not grouped:
            sql += " ORDER BY " + order + " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        items = [_item(row) for row in self.conn.execute(sql, params)]
        for item in items:
            if item["item_id"] in overrides:
                item["candidate_decision"] = overrides[item["item_id"]]
        problem_count = group_sizes = None
        if grouped:
            items, problem_count, group_sizes = _problem_page(items, offset, limit)
            for item in items:
                item["review_priority"] = ("conflict", "destination", "unknown")[_priority(item)]
        for item in items:
            item["machine_prelabel"] = machine_prelabels.hint(labels.get(item["item_id"]))
        sheets = self.conn.execute("""SELECT sheet_id,file_id,filename,sheet_no,sheet_title FROM page_findings
                                    WHERE run_id=? ORDER BY sheet_order,sheet_id""", (self.run_id,))
        available = self.metadata.get("coverage_available", bool(self.key))
        return dict(**self.scope, available=available, items=items, total=total, machine_summary=machine_summary,
                    problem_count=problem_count, group_sizes=group_sizes,
                    reviewed_count=reviewed, limit=limit, offset=offset, sheets=[dict(r) for r in sheets],
                    candidate_summary=candidate_summary, summary=self.metadata.get("physical_coverage_summary"))

    def _row(self, item_id):
        row = self.conn.execute("SELECT i.*,r.decision " + _CURRENT + " AND i.item_id=?",
                                (*self.params, item_id)).fetchone()
        if not row or not self.key:
            raise ValueError("未找到该覆盖对象，请重新校验项目")
        return row

    def _events(self):
        rows = self.conn.execute("SELECT r.decision,r.evidence " + _CURRENT +
                                 " AND r.seq IS NOT NULL ORDER BY r.seq", self.params)
        return [{**json.loads(r["decision"]), **json.loads(r["evidence"])} for r in rows]

    def preview(self, item_id):
        item = json.loads(self._row(item_id)["payload"])
        points = item["coordinates"]
        if not points or not all(len(p) == 2 and all(map(math.isfinite, p)) for p in points):
            raise ValueError("该对象没有可定位的图纸坐标")
        targets = _targets(self.conn, self.run_id, item)
        observed = _observed_targets(item, targets)
        wires, ports = ([item], observed) if item["kind"] == "wire" else (observed, [item])
        binding = item.get("pin_binding") or {}
        trace = item.get("lead_trace") or {}
        highlights = []
        decision = item.get("candidate_decision") or {}
        suggestion = (decision.get("lead") or {}).get("point")
        if decision.get("reason") == "model_conflict" and suggestion:
            points = [*points, suggestion]
            highlights.append(dict(side="geometry", point=suggestion))
        for side in ("geometry", "cad"):
            for endpoint in (trace.get(side) or {}).get("terminals", ()):
                if endpoint.get("point"):
                    points = [*points, endpoint["point"]]
                    highlights.append(dict(side=side, point=endpoint["point"]))
        if trace.get("comparison"):
            drawn = trace["geometry"]
            if trace.get("status") == "review" and len(wires) == 1:
                # Only highlight real traversed segments. A declared target
                # outside this walk affects framing, never the drawn path.
                handles = set(drawn["wire_handles"]) - {wires[0]["handle"]}
                wires.extend(dict(w, branch=True) for _, _, w in targets if w.get("handle") in handles)
        if trace.get("gap"):
            points = [*points, trace["gap"]["endpoint"], trace["gap"]["marker"]]
            if other := trace["gap"].get("same_offset"):
                points.extend([other["endpoint"], other["marker"]])
        if trace.get("status") == "verified" and len(trace["path"]) > 1 and len(wires) == 1:
            handles = [step["handle"] for step in trace["path"]]
            branches = [w for _, _, w in targets if w.get("handle") in handles[1:]]
            if (wires[0]["handle"] == handles[0]
                    and sorted(w["handle"] for w in branches) == sorted(handles[1:])):
                wires = [*wires, *(dict(w, branch=True) for w in branches)]
                points = [*points, trace["peer"]["point"], *(p for w in wires for p in w["coordinates"])]
        role = binding.get("contact_role") or {}
        if role.get("opposite_point"):
            # Frame the symbol and both sides, but highlight only the selected
            # wire. Showing a joined overlay would imply a short across the gap.
            points = [*points, role["opposite_point"], *[h["center"] for h in role.get("captions", ())]]
            if role.get("opposite_lead"):
                points.append(role["opposite_lead"]["peer"]["point"])
        if binding.get("peer") and len(wires) == 1 and wires[0]["handle"] == binding.get("wire_handle"):
            # Show the whole verified net without turning other branches into
            # alternatives or positive examples for the selected lead.
            points = [*points, binding["peer"]["point"]]
            record = binding.get("native_route") or {}
            net = binding.get("net") or (record if record.get("status") == "verified" else {})
            handles = set(net.get("wire_handles") or ())
            branches = [w for _, _, w in targets if w.get("handle") in handles and w["item_id"] != wires[0]["item_id"]]
            if (binding["wire_handle"] in handles and len(branches) == len(handles) - 1
                    and {w["handle"] for w in branches} == handles - {binding["wire_handle"]}):
                wires = [*wires, *(dict(w, branch=True) for w in branches)]
                points.extend(p for w in branches for p in w["coordinates"])
        xs, ys = zip(*points)
        return {"sheet_id": item["sheet_id"], "bbox": (min(xs), min(ys), max(xs), max(ys)),
                "coverage": {"ports": ports, "wires": wires, "selected": item_id, "highlights": highlights}}

    def export(self):
        from dwg_audit.domain.coverage_learning import build_learning_export

        # Historical decisions remain inspectable, including changes and
        # withdrawals. Only _events() contributes training samples.
        rows = self.conn.execute("""SELECT decision,evidence FROM coverage_reviews
            WHERE project_key=? ORDER BY seq""", (self.key,))
        history = (dict(choice=json.loads(r[0]), **json.loads(r[1])) for r in rows)
        return build_learning_export(self._events(), history=history)

    def detail(self, item_id, *, alternative_search=None):
        from dwg_audit.domain.coverage_learning import learning_hints, review_outcome

        row = self._row(item_id)
        item = _item(row)
        if item["coverage_status"] == "candidate":
            _, overrides, _ = self._candidates()
            if item_id in overrides:
                item["candidate_decision"] = overrides[item_id]
        labels, _ = self._machine()
        item["machine_prelabel"] = machine_prelabels.hint(labels.get(item_id), detail=True)
        targets = _targets(self.conn, self.run_id, item, alternative_search)
        history = self.conn.execute("""SELECT decision FROM coverage_reviews
            WHERE project_key=? AND json_extract(evidence,'$.item_id')=? ORDER BY seq DESC""", (self.key, item_id))
        events = self._events()
        event = next((e for e in events if e["item_id"] == item_id), None)
        options = [_option(d, t) for d, _, t in targets[:8]]
        if event and event["alternative_id"] and not alternative_search:
            options.extend(_option(d, t) for d, key, t in targets[8:] if key == event["alternative_id"])
        return dict(**self.scope, item=item, alternatives=options,
                    history=[json.loads(r[0]) for r in history],
                    hints=learning_hints({**observed_item(json.loads(row["payload"])), "project_key": self.key}, events),
                    outcome=review_outcome(event, events) if event else None)

    def decide(self, item_id, *, action, note=None, alternative_id=None, contact=None):
        row = self._row(item_id)
        note = (note or "").strip()
        if action not in (*ACTIONS, "undo") or contact not in (*CONTACTS, None) or len(note) > 2000:
            raise ValueError("无效的确认或备注超过 2000 字")
        if action == "undo" and not row["decision"]:
            raise ValueError("此对象尚无可撤销的确认")
        if action == "undo":
            contact = alternative_id = None
        if contact and action not in ("correct", "confirm"):
            raise ValueError("确认接线前请先确认对象或选择纠正对象")
        if action == "correct" and not (alternative_id or note):
            raise ValueError("请选择纠正对象或填写纠正说明")
        if alternative_id and action != "correct":
            raise ValueError("只有纠正操作可指定备选对象")
        raw = json.loads(row["payload"])
        item = observed_item(raw)
        targets = _targets(self.conn, self.run_id, item)
        question = None
        if item.get("coverage_status") == "candidate":
            _, overrides, _ = self._candidates()
            question = overrides.get(item_id)
        alternative = next((t for _, key, t in targets if key == alternative_id), None)
        if alternative_id and not alternative:
            raise ValueError("备选对象必须是本页可定位的另一类对象")
        decision = dict(event_id=uuid.uuid4().hex, created_at=datetime.now(UTC).isoformat(),
                        run_id=self.run_id, action=action, contact=contact, alternative_id=alternative_id, note=note)
        options = _observed_targets(item, targets) if action in ("confirm", "reject") else []
        target = alternative
        if len(options) == 1:
            target = options[0]
        target_id = target["item_id"] if target else None
        evidence = dict(**self.scope, project_key=self.key, source_sha256=row["source_sha256"],
                        evidence_hash=row["evidence_hash"], item_id=item_id, item=item,
                        alternative=alternative, alternatives=options, alternatives_complete=False,
                        snapshot=_snapshot(raw, targets), question=question,
                        main_question=bool(question and question["queue"] == "pending"))
        self.conn.execute("UPDATE coverage_items SET replay=NULL WHERE run_id=? AND item_id=?",
                          (self.run_id, item_id))
        self.conn.execute("""INSERT INTO coverage_reviews
            (project_key,evidence_hash,alternative_id,alternative_hash,action,decision,evidence)
            VALUES (?,?,?,?,?,?,?)""", (self.key, row["evidence_hash"], target_id,
            self._row(target_id)["evidence_hash"] if target else None, action,
            _json(decision), _json(evidence)))
        return self.detail(item_id)
