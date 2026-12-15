"""Desktop physical inventory and append-only reviews, independent from electrical claims."""
from __future__ import annotations

import hashlib
import json
import math
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from dwg_audit.desktop import machine_prelabels
from dwg_audit.prelabel_schema import observed_item


ACTIONS = ("confirm", "reject", "correct", "duplicate", "uncertain")
CONTACTS = ("confirmed", "rejected", "uncertain")

SCHEMA = """
CREATE TABLE IF NOT EXISTS coverage_items (
    run_id TEXT NOT NULL, item_id TEXT NOT NULL, file_id TEXT NOT NULL, sheet_id TEXT NOT NULL,
    kind TEXT NOT NULL, status TEXT NOT NULL, source_sha256 TEXT, evidence_hash TEXT NOT NULL,
    payload TEXT NOT NULL, PRIMARY KEY (run_id, item_id)
);
CREATE INDEX IF NOT EXISTS coverage_sheet ON coverage_items(run_id, sheet_id, kind);
CREATE TABLE IF NOT EXISTS coverage_reviews (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, project_key TEXT NOT NULL, evidence_hash TEXT NOT NULL,
    alternative_id TEXT, alternative_hash TEXT, action TEXT NOT NULL, decision TEXT NOT NULL,
    evidence TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS coverage_history ON coverage_reviews(project_key, evidence_hash, seq);
"""


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def project_key(project):
    root = Path(project.get("project_root") or project["run"]["input_root"]).resolve()
    return _hash([project["run"]["project_id"], os.path.normcase(str(root))])


def replace_inventory(conn, project):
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
            payload = _json(data)
            # Without a drawing fingerprint, only the original run may reuse this label.
            evidence = _json(observed_item(data)) if "label_ranking" in data else payload
            fingerprint = _hash([source or run["run_id"], evidence])
            yield (run["run_id"], item[f"{kind}_id"], item["file_id"], item["sheet_id"],
                   kind, item["coverage_status"], source, fingerprint, payload)

    conn.executemany("INSERT INTO coverage_items VALUES (?,?,?,?,?,?,?,?,?)", records())


# A changed alternative invalidates a correction too. Never fall back to an older
# decision when the newest one was withdrawn or has a stale target.
_CURRENT = """
FROM coverage_items i
LEFT JOIN coverage_reviews r ON r.seq=(
    SELECT seq FROM coverage_reviews
    WHERE project_key=? AND evidence_hash=i.evidence_hash ORDER BY seq DESC LIMIT 1
) AND r.action!='undo' AND (r.alternative_id IS NULL OR EXISTS(
    SELECT 1 FROM coverage_items a WHERE a.run_id=i.run_id AND a.item_id=r.alternative_id
    AND a.evidence_hash=r.alternative_hash
))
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

    def page(self, *, kind=None, sheet_id=None, status_filter=None, decision_filter=None,
             search=None, limit=100, offset=0):
        if not 1 <= limit <= 5000 or offset < 0:
            raise ValueError("Invalid coverage pagination")
        query = _CURRENT
        params = list(self.params)
        labels, machine_summary = self._machine()
        order = "i.sheet_id,i.item_id"
        for column, value in (("i.kind", kind), ("i.sheet_id", sheet_id), ("i.status", status_filter)):
            if value and value != "all":
                query += f" AND {column}=?"
                params.append(value)
        if search and search.strip():
            query += " AND instr(lower(i.payload), lower(?))>0"
            params.append(search.strip())
        if decision_filter == "ranker_difference":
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
        rows = self.conn.execute("SELECT i.item_id,i.payload,r.decision " + query +
                                 " ORDER BY " + order + " LIMIT ? OFFSET ?", (*params, limit, offset))
        items = [{**_item(r), "machine_prelabel": machine_prelabels.hint(labels.get(r["item_id"]))} for r in rows]
        sheets = self.conn.execute("""SELECT sheet_id,file_id,filename,sheet_no,sheet_title FROM page_findings
                                    WHERE run_id=? ORDER BY sheet_order,sheet_id""", (self.run_id,))
        available = self.metadata.get("coverage_available", bool(self.key))
        return dict(**self.scope, available=available, items=items, total=total, machine_summary=machine_summary,
                    reviewed_count=reviewed, limit=limit, offset=offset, sheets=[dict(r) for r in sheets],
                    summary=self.metadata.get("physical_coverage_summary"))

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
                "coverage": {"ports": ports, "wires": wires, "selected": item_id}}

    def export(self):
        from dwg_audit.domain.coverage_learning import build_learning_export

        return build_learning_export(self._events())

    def detail(self, item_id, *, alternative_search=None):
        from dwg_audit.domain.coverage_learning import learning_hints, review_outcome

        row = self._row(item_id)
        item = _item(row)
        labels, _ = self._machine()
        item["machine_prelabel"] = machine_prelabels.hint(labels.get(item_id), detail=True)
        targets = _targets(self.conn, self.run_id, item, alternative_search)
        history = self.conn.execute("""SELECT decision FROM coverage_reviews
            WHERE project_key=? AND evidence_hash=? ORDER BY seq DESC""", (self.key, row["evidence_hash"]))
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
        item = observed_item(json.loads(row["payload"]))
        targets = _targets(self.conn, self.run_id, item)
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
                        alternative=alternative, alternatives=options, alternatives_complete=False)
        self.conn.execute("""INSERT INTO coverage_reviews
            (project_key,evidence_hash,alternative_id,alternative_hash,action,decision,evidence)
            VALUES (?,?,?,?,?,?,?)""", (self.key, row["evidence_hash"], target_id,
            self._row(target_id)["evidence_hash"] if target else None, action,
            _json(decision), _json(evidence)))
        return self.detail(item_id)
