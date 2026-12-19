"""Build blind physical-port tasks and reconcile two independent JSONL replies.

python -m dwg_audit.prelabel --root runs --output tasks --blind-only
python -m dwg_audit.prelabel --root runs --output packages --terra t --luna l --require-complete

Return one row per sample with identity (including dxf_sha256 and sample_version) copied verbatim, model, reason,
numeric confidence in [0,1], and port/touch/direct each set to yes/no/unknown.
No response is treated as a vote by a human or an electrical claim.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
import tempfile

from dwg_audit.prelabel_schema import (
    CATEGORIES, IDENTITY, QUESTIONS, SCHEMA, VIEWS, _hash, _json, display_reply, native_records,
    physical_sample_hash, priority, reconcile, review_views,
)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _wire(port, wires):
    from dwg_audit.audit.project_symbol_discovery import CONTACT_TOL

    contacts = port["wire_contacts"]
    if len(contacts) > 1 or "TARGET_WIRE_AMBIGUOUS" in port["reason_codes"]:
        return "ambiguous_wire", None, {}
    if not contacts:
        return "no_wire", None, {}
    contact, = contacts
    handle = contact["wire_handle"]
    scope = (port["file_id"], port["sheet_id"])
    if (contact["file_id"], contact["sheet_id"]) != scope:
        raise ValueError(f"Cross-sheet contact for {port['port_id']}")
    matches = [w for w in wires[(*scope, handle)]
               if any(math.dist(end, (contact["x"], contact["y"])) <= CONTACT_TOL for end in w["coordinates"])]
    if len(matches) != 1:
        return "ambiguous_wire" if matches else "missing_wire_record", handle, {}
    wire, = matches
    for record in (contact, port.get("native_evidence") or {}):
        if record.get("wire_id") and record["wire_id"] != wire["wire_id"]:
            raise ValueError(f"Wire identity mismatch for {port['port_id']}")
    return "unique", handle, wire


def _review_order(row):
    # A search order for manual inspection, independent of eligibility and desktop decisions.
    return (not row["unanimous_without_records"], not row["unassigned_number"], priority(row), _key(row))


def _samples(findings, project_id, *, blind):
    import ezdxf
    import pyarrow.parquet as pq

    from dwg_audit.audit.prelabel_cad import Drawing, unknown
    from dwg_audit.report.physical_coverage import read_physical_coverage

    sources = pq.read_table(findings / "source_files.parquet",
                            columns=["file_id", "path", "sha256", "dxf_path"]).to_pylist()
    by_file = {s["file_id"]: s for s in sources}
    if len(by_file) != len(sources):
        raise ValueError(f"Duplicate file_id in {findings}")
    ports, wires = defaultdict(list), defaultdict(list)
    for row in read_physical_coverage(findings):
        if row["project_id"] != project_id:
            raise ValueError(f"Mixed project IDs in {findings}")
        if row["kind"] == "port" and row["coverage_status"] == "candidate":
            ports[row["file_id"]].append(row)
        elif row["kind"] == "wire":
            wires[(row["file_id"], row["sheet_id"], row["handle"])].append(row)
    for file_id, candidates in sorted(ports.items()):
        source = by_file[file_id]
        if _digest(Path(source["path"])) != source["sha256"]:
            raise ValueError(f"Source DWG changed: {source['path']}")
        path = Path(source["dxf_path"]) if source["dxf_path"] else None
        dxf_hash = _digest(path) if path and path.is_file() else None
        drawing = None
        if not blind and dxf_hash:
            try:
                drawing = Drawing(path)
            except (ezdxf.DXFError, OSError, UnicodeError):
                pass  # Preserve the affected tasks as unknown.
        for port in candidates:
            state, handle, wire = _wire(port, wires)
            evidence = physical_sample_hash(source["sha256"], port)
            task = {k: port[k] for k in ("project_id", "file_id", "sheet_id", "port_id", "instance_path",
                                          "insert_handle", "definition", "marker_handle", "coordinates")}
            task.update(schema_version=SCHEMA, evidence_hash=evidence, source_sha256=source["sha256"],
                        source_path=source["path"], dxf_path=source["dxf_path"], dxf_sha256=dxf_hash,
                        wire_state=state, wire_handle=handle, wire_id=wire.get("wire_id"),
                        wire_layer=wire.get("layer"), wire_coordinates=wire.get("coordinates"),
                        sample_version=_hash([SCHEMA, evidence, dxf_hash, wire]))
            if not blind:
                task["native_records"] = native_records(port)
                task["cad"] = drawing.verify(task) if drawing else unknown(
                    "invalid_dxf" if dxf_hash else "missing_dxf")
            yield task


def _key(row):
    return row["project_id"], row["port_id"]


def _responses(paths, tasks, used_files):
    answers = {}
    files = []
    for source in paths:
        if source.is_dir():
            members = sorted(source.glob("*.jsonl"))
            if not members:
                raise ValueError(f"No JSONL in {source}")
            files.extend(members)
        else:
            files.append(source)
    for path in files:
        if path.resolve() in used_files:
            raise ValueError(f"Model input file duplicate: {path}")
        used_files.add(path.resolve())
        with path.open(encoding="utf-8-sig") as stream:
            for number, line in enumerate(stream, 1):
                where = f"{path}:{number}"
                row = json.loads(line)
                if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in IDENTITY[:4]):
                    raise ValueError(f"{where}: invalid response identity")
                key = _key(row)
                if key in answers or key not in tasks:
                    raise ValueError(f"{where}: duplicate or foreign sample {key}")
                for field in IDENTITY:
                    if field not in row or row[field] != tasks[key][field]:
                        raise ValueError(f"{where}: stale or missing {field} for {key}")
                answers[key] = row
    return answers


def _check_independence(labels):
    """Detect accidental whole-project copies, without inferring authorship from a model name."""
    projects = defaultdict(list)
    for row in labels:
        projects[row["project_id"]].append(row["responses"])
    for project, replies in projects.items():
        if len(replies) < 2 or any(not (pair["terra"] and pair["luna"]) for pair in replies):
            continue
        long_reasons = 0
        for pair in replies:
            a, b = pair["terra"], pair["luna"]
            reason = "".join(a["reason"].casefold().split())
            if ("".join(b["reason"].casefold().split()) != reason
                    or any(a[k] != b[k] for k in (*QUESTIONS, "confidence"))):
                break
            if len(reason) >= 40:
                long_reasons += 1
        else:
            if long_reasons >= 2:
                raise ValueError(f"Identical model response bundles for {project}")


def _portable(row):
    compact = {k: v for k, v in row.items() if k not in ("source_path", "dxf_path")}
    compact["responses"] = {source: display_reply(response) for source, response in row["responses"].items()}
    return compact


def build(roots, output, *, terra=(), luna=(), blind=False, require_complete=False):
    from dwg_audit.report.physical_coverage import DETAILS_NAME

    if blind and (terra or luna or require_complete):
        raise ValueError("Blind export does not accept responses")
    tasks, projects = {}, {}
    for root in roots:
        files = sorted(root.rglob(DETAILS_NAME))
        if not files:
            raise ValueError(f"No {DETAILS_NAME} under {root}")
        for details in files:
            findings = details.parent
            project = json.loads((findings / "findings.json").read_text(encoding="utf-8"))["project_id"]
            if project in projects:
                raise ValueError(f"Duplicate project: {project}")
            projects[project] = 0
            for task in _samples(findings, project, blind=blind):
                if _key(task) in tasks:
                    raise ValueError(f"Duplicate candidate: {_key(task)}")
                tasks[_key(task)] = task
                projects[project] += 1
    summary = dict(schema_version=SCHEMA, projects=projects, samples=len(tasks), blind=blind)
    exports = {}
    if blind:
        exports["blind_tasks.jsonl"] = [tasks[key] for key in sorted(tasks)]
    else:
        used_files = set()
        a, b = _responses(terra, tasks, used_files), _responses(luna, tasks, used_files)
        if require_complete and (a.keys() != tasks.keys() or b.keys() != tasks.keys()):
            raise ValueError(f"Missing responses: Terra {len(tasks) - len(a)}, Luna {len(tasks) - len(b)}")
        labels = [reconcile(tasks[key], a.get(key), b.get(key)) for key in sorted(tasks)]
        _check_independence(labels)
        for label in labels:
            label.update(review_views(label, label["native_records"]))
        exports["machine_prelabels.jsonl"] = labels
        exports["review_queue.jsonl"] = sorted(labels, key=_review_order)
        exports["portable/machine_prelabels.jsonl"] = map(_portable, labels)
        summary["cad"] = {q: Counter(r["cad"][q] for r in labels) for q in QUESTIONS}
        summary.update(responses=dict(terra=len(a), luna=len(b)),
                       categories=Counter(CATEGORIES[priority(r)] for r in labels),
                       native_records=Counter(r["native_records"]["group"] for r in labels),
                       **{view: sum(r[view] for r in labels) for view in VIEWS},
                       wire_states=Counter(r["wire_state"] for r in labels),
                       suggestions={q: Counter(r["suggestion"][q] for r in labels) for q in QUESTIONS},
                       flags=Counter(flag for r in labels for flag in r["flags"]))
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temp:
        for name, rows in exports.items():
            (Path(temp) / name).parent.mkdir(exist_ok=True)
            with (Path(temp) / name).open("w", encoding="utf-8", newline="\n") as stream:
                for row in rows:
                    stream.write(_json(row) + "\n")
        name = "blind_summary.json" if blind else "summary.json"
        (Path(temp) / name).write_text(_json(summary) + "\n", encoding="utf-8")
        for file in (*exports, name):
            (output / file).parent.mkdir(exist_ok=True)
            (Path(temp) / file).replace(output / file)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, action="append", required=True, help="Findings directory or run tree")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--blind-only", action="store_true", help="Export tasks without answers or CAD verdicts")
    parser.add_argument("--require-complete", action="store_true", help="Refuse to publish if any reply is missing")
    for name in ("terra", "luna"):
        parser.add_argument("--" + name, type=Path, action="append", default=[], help="Reply JSONL or directory")
    args = parser.parse_args()
    try:
        print(_json(build(args.root, args.output, terra=args.terra, luna=args.luna,
                          blind=args.blind_only, require_complete=args.require_complete)))
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
