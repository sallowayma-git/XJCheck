"""Build the port-naming dataset from production project outputs (folders that contain ``findings/``).

Features come from the drawing only (``dwg_audit.audit.port_features``). Labels are the native CAD records
the rule engine already resolved.

``python -m tools.port_reader.dataset --runs <folder or list file> --out <dir>``

A project's index is its line in the list file, or its position among the sorted project folders. Each project
becomes ``<out>/<index>.pkl``, one row per contacted port:

- ``f`` (A, TEXTS + FAR_DEVICES, TEXT_FEATURES) candidate texts, ``mk`` their mask, ``tx`` their strings;
- ``p`` (A, PORT_FEATURES) the port and its symbol; ``n`` (A, NEIGHBOURS, 12) other ports, ``nk`` their mask;
- ``y`` (A, 3) name slot, owner-label slot and kind (NONE, UNLABELLED, NOT_CANDIDATE, NOT_VISIBLE when negative);
- ``m`` evaluation metadata, never an input: (project, sheet, port id, definition, category, coverage status,
  in audit scope, native identity, point).
"""

import argparse
import json
import pickle
import re
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pyarrow.parquet as pq

from dwg_audit.audit.native_block_recognition import _facts_of, _names, _sw_index, _wire_points
from dwg_audit.audit.port_features import (
    DEVICE_LABEL, SheetDrawing, drawn_primitive, normalize_name, padded_inputs, readable_text,
)
from dwg_audit.report.physical_coverage import read_physical_coverage

NONE, UNLABELLED, NOT_CANDIDATE, NOT_VISIBLE = -1, -2, -3, -4
KINDS = {"端子": 0, "装置端子": 1, "内部元件": 2, "线圈": 2, "接插件": 3, "接地": 4}
TERMINALS = ("端子", "装置端子")


def name_variants(value):
    """The normalized name and, for a short range, its members."""
    return {normalize_name(name) for name in _names(normalize_name(value))}


def _decoded(value):
    if isinstance(value, str) and value[:1] in ("{", "["):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _records(findings, name):
    rows = pq.read_table(findings / f"{name}.parquet").to_pylist()
    return [{key: _decoded(value) for key, value in row.items()} for row in rows]


def load_project(folder):
    """The inputs of one project: coverage rows, native port records, texts and visible model primitives."""
    findings = Path(folder) / "findings"
    rows = defaultdict(list)
    for row in read_physical_coverage(findings):
        rows[row["kind"]].append(row)
    columns = ["sheet_id", "layout_name", "visible", "nested_path", "entity_handle", "parent_handle",
               "primitive_kind", "layer", "bbox_min_x", "bbox_min_y", "bbox_max_x", "bbox_max_y"]
    return SimpleNamespace(
        ports=rows["port"], wires=rows["wire"],
        native_ports=[SimpleNamespace(**row) for row in _records(findings, "sw_ports")],
        texts=[SimpleNamespace(**row) for row in _records(findings, "texts")],
        primitives=[SimpleNamespace(**row) for row in
                    pq.read_table(findings / "primitive_segments.parquet", columns=columns).to_pylist()])


def _labels(record, chosen, texts, visible):
    """(name slot, owner slot, kind, category) from the native record of a port."""
    if record is None:
        return UNLABELLED, UNLABELLED, UNLABELLED, ""
    name = owner = kind = UNLABELLED
    category = record.category
    label = record.label.get("text_id") if record.label.get("resolved") else None
    pin = (record.pin.get("text_id")
           if record.pin.get("resolved") and str(record.pin.get("value") or "").strip() else None)
    label_value = normalize_name(record.label.get("value")) if label else ""
    slots = {texts[z].text_id: slot for slot, z in enumerate(chosen)}
    slot_of = lambda text_id: slots.get(text_id, NOT_CANDIDATE if text_id in visible else NOT_VISIBLE)
    terminal = category in TERMINALS
    if pin:
        name = slot_of(pin)
        owner = slot_of(label) if label else UNLABELLED
    elif label and terminal and (category == "端子" or re.search(r"n.*\d", label_value)):
        name, owner = slot_of(label), NONE
    elif label and not terminal:
        name, owner = NONE, slot_of(label)
    if label:
        kind = KINDS.get(category, 3)
    if category in ("内部元件", "线圈") and label and not DEVICE_LABEL.match(label_value):
        kind = 3
    if category == "接地":
        kind = 4
    return name, owner, kind, category


def build_arrays(project, index):
    """All rows of one project (the dictionary described in the module docstring)."""
    facts, _ = _sw_index(SimpleNamespace(ports=project.native_ports, part_instances=[]))
    records = {record.record_id: record for record in project.native_ports}
    texts, primitives, ports, wires = (defaultdict(list) for _ in range(4))
    for text in project.texts:
        if readable_text(text):
            texts[text.sheet_id].append(text)
    for item in project.primitives:
        if drawn_primitive(item):
            primitives[item.sheet_id].append(item)
    for port in project.ports:
        if port["coverage_status"] != "candidate" and port.get("contact_observed"):
            ports[port["sheet_id"]].append(port)
    for wire in project.wires:
        if _wire_points(wire):
            wires[wire["sheet_id"]].append(_wire_points(wire))

    rows = defaultdict(list)
    for sheet_id, sheet_ports in ports.items():
        sheet_texts = texts[sheet_id]
        if not sheet_texts:
            continue
        sheet = SheetDrawing([(port["coordinates"], port.get("insert_handle") or port["port_id"]) for port in sheet_ports],
                             sheet_texts, primitives[sheet_id], wires[sheet_id])
        visible = {text.text_id for text in sheet_texts}
        for position, port in enumerate(sheet_ports):
            chosen, features = sheet.candidates(position)
            record = next((records[key] for key in port["producer_ids"] if key in records), None)
            name, owner, kind, category = _labels(record, chosen, sheet_texts, visible)
            native = _facts_of(port, facts)
            rows["f"].append(features)
            rows["p"].append(sheet.port_features(position))
            rows["n"].append(sheet.neighbour_features(position))
            rows["y"].append((name, owner, kind))
            rows["tx"].append([sheet.names[z] for z in chosen])
            rows["m"].append((index, sheet_id, port["port_id"], port["definition"], category,
                              port["coverage_status"], bool(port["in_audit_scope"]),
                              normalize_name(native["identity"]) if native else "",
                              tuple(sheet.points[position])))
    return _arrays(rows)


def _arrays(rows):
    return dict(**padded_inputs(rows["f"], rows["p"], rows["n"]), y=np.array(rows["y"], int).reshape(-1, 3),
                tx=rows["tx"], m=rows["m"])


def project_folders(runs):
    """Project folders in index order: the lines of a list file, or the sorted folders that hold findings/."""
    runs = Path(runs)
    if runs.is_file():
        return [Path(line.strip()) for line in runs.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    return sorted({findings.parent for findings in runs.rglob("findings") if findings.is_dir()})


def stored_indexes(data):
    return sorted(int(path.stem) for path in Path(data).glob("*.pkl") if path.stem.isdigit())


def load_project_arrays(data, index):
    with open(Path(data) / f"{index:02d}.pkl", "rb") as stream:
        return pickle.load(stream)


def load_arrays(data, indexes):
    """The rows of several projects, concatenated in the order given."""
    parts = [load_project_arrays(data, index) for index in indexes]
    return dict(**{key: np.concatenate([part[key] for part in parts]) for key in ("f", "mk", "p", "n", "nk", "y")},
                tx=[texts for part in parts for texts in part["tx"]], m=[row for part in parts for row in part["m"]])


def read_folds(path):
    """A JSON list of lists of project indexes; each inner list is one held-out group of cabinet families."""
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _build_one(job):
    index, folder, out = job
    arrays = build_arrays(load_project(folder), index)
    with open(Path(out) / f"{index:02d}.pkl", "wb") as stream:
        pickle.dump(arrays, stream)
    return index, len(arrays["m"])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", required=True, help="folder of project outputs, or a file listing them")
    parser.add_argument("--out", required=True)
    parser.add_argument("--only", type=int, nargs="*", help="project indexes to build")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    folders = project_folders(args.runs)
    Path(args.out).mkdir(parents=True, exist_ok=True)
    jobs = [(index, folder, args.out) for index, folder in enumerate(folders)
            if args.only is None or index in args.only]
    with ProcessPoolExecutor(args.workers) as pool:
        for index, count in pool.map(_build_one, jobs):
            print(f"{index:02d} {count} ports {folders[index]}")


if __name__ == "__main__":
    main()
