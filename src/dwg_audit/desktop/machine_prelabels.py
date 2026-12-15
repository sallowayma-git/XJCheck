"""Read-only hints over a current snapshot. No imports from the CAD pipeline."""
from __future__ import annotations

from functools import lru_cache
import json
import math
import os
from pathlib import Path
import sys

from dwg_audit.prelabel_schema import (
    CATEGORIES, DIRECT_NOTE, QUESTIONS, SCHEMA, VIEWS, _hash, _json, display_reply, native_records,
    observed_item, physical_sample_hash, priority, reconcile, review_views,
)


FILENAME = "machine_prelabels.jsonl"
FILTERS = tuple("machine_" + name for name in ("pending", *CATEGORIES, *VIEWS))


def locate(database, portable=None):
    override = os.getenv("DWG_AUDIT_MACHINE_PRELABELS")
    if override:
        return Path(override).expanduser()
    local = database.parent / FILENAME
    if local.is_file():
        return local
    if portable:
        return Path(portable)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / FILENAME
    return local


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _point(point):
    return isinstance(point, list) and len(point) == 2 and all(_number(v) for v in point)


def _validate_cad(cad, wire_id):
    if (not isinstance(cad, dict) or any(cad.get(q) not in ("yes", "no", "unknown") for q in QUESTIONS)
            or not isinstance(cad.get("reasons"), list) or not all(isinstance(s, str) for s in cad["reasons"])):
        raise ValueError("Invalid CAD verdict")
    for key in ("tolerance", "discovery_tolerance", "distance", "marker_distance",
                "marker_to_wire_distance", "far_marker_distance"):
        if key in cad and (not _number(cad[key]) or cad[key] < 0):
            raise ValueError("Invalid CAD distance")
    for key in ("near_markers", "far_markers", "far_adjacent_lines"):
        if not isinstance(cad.get(key, []), list):
            raise ValueError("Invalid CAD entity list")
        for entity in cad.get(key, []):
            if not isinstance(entity, dict):
                raise ValueError("Invalid CAD entity")
            if key == "far_adjacent_lines":
                if (not isinstance(entity.get("handle"), str) or not isinstance(entity.get("layer"), str)
                        or type(entity.get("at_endpoint")) is not bool):
                    raise ValueError("Invalid adjacent line")
            elif (not _point(entity.get("point")) or not all(isinstance(entity.get(k), str)
                    for k in ("insert_handle", "marker_handle", "number"))):
                raise ValueError("Invalid terminal marker")
    if "far" in cad and not _point(cad["far"]):
        raise ValueError("Invalid far endpoint")
    if "line" in cad and (not isinstance(cad["line"], list) or len(cad["line"]) != 2
                          or not all(_point(p) for p in cad["line"])):
        raise ValueError("Invalid line geometry")
    if (cad["port"] == "yes" and len(cad.get("near_markers", [])) != 1
            or cad["touch"] != "unknown" and (not wire_id or "line" not in cad)
            or cad["direct"] == "yes" and (len(cad.get("far_markers", [])) != 1 or "far" not in cad
                                            or cad["port"] != "yes" or cad["touch"] != "yes")):
        raise ValueError("Missing CAD evidence")


def _validate(row):
    if row["schema_version"] != SCHEMA or row["origin"] != "machine_proposal" or any(
            row[name] is not False for name in ("human_confirmed", "training_eligible", "audit_eligible",
                                                 "electrical_union_eligible")):
        raise ValueError("Unsupported machine suggestion")
    replies = row["responses"]
    if not isinstance(replies, dict) or set(replies) != {"terra", "luna"}:
        raise ValueError("Invalid reply sources")
    _validate_cad(row["cad"], row["wire_id"])
    task = {k: v for k, v in row.items() if k not in (
        "origin", "human_confirmed", "training_eligible", "audit_eligible", "electrical_union_eligible",
        "responses", "suggestion", "flags", "direct_note")}
    expected = reconcile(task, replies["terra"], replies["luna"])
    if expected["suggestion"] != row["suggestion"] or expected["flags"] != row["flags"]:
        raise ValueError("Inconsistent suggestion")
    priority(row)


@lru_cache(maxsize=2)
def _read(path, modified, size):
    projects = {}
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            row = json.loads(line)
            _validate(row)
            labels = projects.setdefault(row["project_id"], {})
            if row["port_id"] in labels:
                raise ValueError("Duplicate suggestion")
            labels[row["port_id"]] = row
    return projects


def _matches(conn, run_id, record, row, port):
    if (not record["source_sha256"] or record["source_sha256"] != row["source_sha256"]
            or record["evidence_hash"] != _hash([record["source_sha256"], _json(observed_item(port))])
            or physical_sample_hash(record["source_sha256"], port) != row["evidence_hash"]):
        return False
    if any(row[key] != port[key] for key in ("project_id", "port_id", "file_id", "sheet_id", "instance_path",
                                              "insert_handle", "marker_handle", "definition", "coordinates")):
        return False
    contacts = port.get("wire_contacts", [])
    handle = contacts[0]["wire_handle"] if len(contacts) == 1 else None
    if row["wire_handle"] != handle:
        return False
    wire = {}
    if row["wire_id"]:
        if not handle or (port.get("native_evidence") or {}).get("wire_id") != row["wire_id"]:
            return False
        target = conn.execute("""SELECT payload FROM coverage_items WHERE run_id=? AND item_id=?
                              AND file_id=? AND sheet_id=? AND kind='wire' AND source_sha256=?""",
                              (run_id, row["wire_id"], row["file_id"], row["sheet_id"], row["source_sha256"])).fetchone()
        if not target:
            return False
        wire = json.loads(target[0])
        wire.pop("item_id")
        if wire["handle"] != handle or wire["coordinates"] != row["wire_coordinates"]:
            return False
    elif (port.get("native_evidence") or {}).get("wire_id"):
        return False
    return row["sample_version"] == _hash([SCHEMA, row["evidence_hash"], row["dxf_sha256"], wire])


def load(conn, path, project_id, current, params):
    """Join only verified, active suggestions. Old databases and unreadable files stay usable."""
    summary = dict.fromkeys(("matched", "pending", "stale", *CATEGORIES, *VIEWS), 0)
    try:
        stat = path.stat()
        labels = _read(path, stat.st_mtime_ns, stat.st_size).get(project_id, {})
        matched = {}
        if labels:
            query = ("SELECT i.item_id,i.source_sha256,i.evidence_hash,i.payload,r.action " + current
                     + " AND i.kind='port' AND i.status='candidate'")
            for record in conn.execute(query, params):
                key = record["item_id"]
                row = labels.get(key)
                if not row:
                    continue
                port = json.loads(record["payload"])
                if _matches(conn, params[1], record, row, port):
                    # Never use packaged assertions about missing records for these views.
                    matched[key] = {**row, **review_views(row, native_records(port))}
                    if record["action"] in (None, "uncertain"):
                        summary["pending"] += 1
                        summary[CATEGORIES[priority(row)]] += 1
                        for view in VIEWS:
                            summary[view] += int(matched[key][view])
        summary.update(status="ready" if matched else "unmatched", matched=len(matched),
                       stale=len(labels) - len(matched))
        return matched, summary
    except FileNotFoundError:
        summary["status"] = "missing"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
        summary = dict.fromkeys(summary, 0)
        summary["status"] = "invalid"
    return {}, summary


def hint(row, *, detail=False):
    if not row:
        return None
    result = {field: row[field] for field in ("origin", "sample_version", "suggestion", "flags")}
    result["category"] = CATEGORIES[priority(row)]
    result.update({field: row[field] for field in ("native_records", *VIEWS) if field in row})
    if detail:
        replies = {key: display_reply(reply) for key, reply in row["responses"].items()}
        result.update(cad=row["cad"], responses=replies, direct_note=DIRECT_NOTE)
    return result
