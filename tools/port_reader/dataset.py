"""Build the port-naming dataset from production project outputs (folders that contain ``findings/``).

Features come from the drawing only: texts, symbol shape and wires. Block names, handles, XDATA and native records
are never features; handles only group the primitives and ports of one symbol. Labels are the native CAD records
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
from dwg_audit.report.physical_coverage import read_physical_coverage

TEXTS, FAR_DEVICES, NEIGHBOURS = 20, 10, 8  # nearest texts, further device labels, other ports
# Columns of a candidate text: 0:2 offset from the port, 2:4 from the symbol centre (both log), 4:12 box and
# clipped offsets, then distance, the column below, height, rotated, repeat count, far-device flag and patterns.
POSITION_COLUMNS = slice(0, 12)
FROM_PORT, FROM_CENTRE, CLOSER_PORT = slice(0, 2), slice(2, 4), 13
PATTERN_FEATURES = 10
TEXT_FEATURES, PORT_FEATURES, NEIGHBOUR_FEATURES = 28, 18, 12
# Pattern columns: the positions of PATTERNS below, then CJK, has-space and length.
DEVICE_PATTERN, NAME_PATTERNS = 2, (1, 3, 4)  # 3-4 digit number or full name; [1:] full names
NONE, UNLABELLED, NOT_CANDIDATE, NOT_VISIBLE = -1, -2, -3, -4
KINDS = {"端子": 0, "装置端子": 1, "内部元件": 2, "线圈": 2, "接插件": 3, "接地": 4}
TERMINALS = ("端子", "装置端子")

DEVICE_LABEL = re.compile(r"^(?:\d+-)*\d*n$")
PATTERNS = [re.compile(pattern) for pattern in (
    r"^\d{1,2}$", r"^\d{3,4}$", DEVICE_LABEL.pattern, r"^(?:\d+-)*\d*n.*\d",
    r"^[\d-]*[a-z][a-z'\d-]*\d+(?:~\d+)?$", r"^[\d-]*[a-z']+\d*-\d+$", r"^[a-z'+\-]{1,4}$")]


def normalize_name(value):
    text = re.sub(r"^[@&*\s]+|[@&*\s]+$", "", str(value or "").casefold())
    return re.sub(r"(?<=[a-z])-(?=\d)", "", text)


def name_variants(value):
    """The normalized name and, for a short range, its members."""
    return {normalize_name(name) for name in _names(normalize_name(value))}


def text_patterns(value):
    name = normalize_name(value)
    return [float(bool(pattern.match(name))) for pattern in PATTERNS] + [
        float(bool(re.search("[\u4e00-\u9fff]", name))), float(" " in name.strip()), min(len(name), 16) / 8]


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
        primitives=pq.read_table(findings / "primitive_segments.parquet", columns=columns).to_pylist())


def _text_box(text):
    geometry = getattr(text, "text_geometry_json", None)
    if isinstance(geometry, dict) and geometry.get("corners"):
        return [*np.min(geometry["corners"], 0), *np.max(geometry["corners"], 0)]
    return [text.bbox_min_x, text.bbox_min_y, text.bbox_max_x, text.bbox_max_y]


def _log_scale(value):
    return np.sign(value) * np.log1p(np.abs(value)) / 2


class _SheetDrawing:
    """Everything the features of one sheet are computed from."""

    def __init__(self, ports, texts, primitives, wires):
        self.texts = texts
        self.boxes = np.array([_text_box(text) for text in texts], float)
        self.centres = (self.boxes[:, :2] + self.boxes[:, 2:]) / 2
        self.heights = np.array([text.height or 2.5 for text in texts], float)
        self.names = [normalize_name(text.text) for text in texts]
        self.patterns = np.array([text_patterns(text.text) for text in texts])
        repeats = Counter(self.names)
        self.repeats = np.array([min(repeats[name], 20) for name in self.names]) / 20
        numbered = [height for height, name in zip(self.heights, self.names) if re.search(r"\d", name)]
        self.unit = unit = float(np.median(numbered)) if numbered else 2.5  # the sheet's usual text height

        symbols, frame = defaultdict(list), []
        for item in primitives:
            box = (item["bbox_min_x"], item["bbox_min_y"], item["bbox_max_x"], item["bbox_max_y"])
            for key in {str(item["parent_handle"] or ""),
                        str(item["nested_path"] or "").strip("/").split("/")[0]} - {""}:
                symbols[key].append((item["primitive_kind"], box))
            sides = box[2] - box[0], box[3] - box[1]
            if item["layer"].upper() != "CONNECT" and max(sides) > 12 * unit and min(sides) < .1:
                frame.append(box)
        self.frame = np.array(frame) if frame else np.zeros((0, 4))
        self.wires = np.array(wires).reshape(-1, 4) if wires else np.zeros((0, 4))

        self.ports = ports
        self.points = np.array([np.mean([q[:2] for q in port["coordinates"]], 0) for port in ports])
        self.inserts = [port.get("insert_handle") or port["port_id"] for port in ports]
        members = defaultdict(list)
        for index, insert in enumerate(self.inserts):
            members[insert].append(index)
        self.shapes = {insert: self._shape(symbols.get(str(insert), []), indexes)
                       for insert, indexes in members.items()}

    def _shape(self, primitives, port_indexes):
        """(centre, shape features) of one symbol; without primitives its ports give the extent."""
        kinds = Counter(kind for kind, _ in primitives)
        points = self.points[port_indexes]
        boxes = np.array([box for _, box in primitives]) if primitives else np.array(
            [[*points.min(0), *points.max(0)]])
        low, high = boxes[:, :2].min(0), boxes[:, 2:].max(0)
        count = lambda word: sum(number for kind, number in kinds.items() if word in str(kind).lower())
        features = np.array([
            *np.clip((high - low) / self.unit, 0, 30) / 5, np.log1p(count("line")) / 3,
            np.log1p(count("circle")) / 2, np.log1p(count("arc")) / 2, np.log1p(len(primitives)) / 4,
            np.log1p(len(port_indexes)) / 3, float(not primitives)])
        return (low + high) / 2, features

    def candidates(self, index):
        """Indexes and features of the texts a port may be named by."""
        unit, point, centre = self.unit, self.points[index], self.shapes[self.inserts[index]][0]
        gap = np.maximum(np.maximum(self.boxes[:, :2] - point, point - self.boxes[:, 2:]), 0)
        distance = np.hypot(*gap.T)
        nearest = np.argsort(distance, kind="stable")[:TEXTS]
        far_devices = [z for z in np.argsort(np.hypot(*(self.centres - point).T))
                       if self.patterns[z, DEVICE_PATTERN] and z not in set(nearest)][:FAR_DEVICES]
        chosen = np.array([*nearest, *far_devices], int)

        from_port = (self.centres[chosen] - point) / unit
        from_centre = (self.centres[chosen] - centre) / unit
        box = (self.boxes[chosen] - np.tile(point, 2)) / unit
        others, own = np.arange(len(self.ports)) != index, self.points
        closest_other = np.array([
            np.min(np.where(others, np.maximum(np.abs(own[:, 0] - self.centres[z, 0]),
                                               np.abs(own[:, 1] - self.centres[z, 1])), 1e9))
            if len(self.ports) > 1 else 1e9 for z in chosen])
        mine = np.maximum(np.abs(point[0] - self.centres[chosen, 0]), np.abs(point[1] - self.centres[chosen, 1]))
        rotated = np.abs(np.array([self.texts[z].rotation_deg or 0 for z in chosen])) % 180 > 45
        features = np.concatenate([
            _log_scale(from_port), _log_scale(from_centre), _log_scale(box),
            np.clip(from_port, -6, 6) / 3, np.clip(from_centre, -6, 6) / 3,
            _log_scale(distance[chosen] / unit)[:, None],
            np.clip((closest_other - mine) / unit, -4, 4)[:, None] / 2,
            (self.heights[chosen] / unit)[:, None].clip(0, 3),
            rotated[:, None].astype(float), self.repeats[chosen][:, None],
            np.array([z in set(far_devices) for z in chosen], float)[:, None], self.patterns[chosen]], 1)
        return chosen, features

    def port_features(self, index):
        """Symbol shape, place on the symbol, wire directions and distances to the frame lines."""
        unit, point = self.unit, self.points[index]
        centre, shape = self.shapes[self.inserts[index]]
        directions = np.zeros(4)  # right, left, up, down
        if len(self.wires):
            for start, end in ((self.wires[:, :2], self.wires[:, 2:]), (self.wires[:, 2:], self.wires[:, :2])):
                touching = np.hypot(*(start - point).T) < .35 * unit
                for v in (end - start)[touching]:
                    directions[(0 if v[0] > 0 else 1) if abs(v[0]) >= abs(v[1]) else (2 if v[1] > 0 else 3)] = 1
        frame = np.full(4, 3.)
        lines = self.frame
        if len(lines):
            upright = lines[(lines[:, 2] - lines[:, 0] < .1) & (lines[:, 1] <= point[1])
                            & (lines[:, 3] >= point[1]), 0] - point[0]
            level = lines[(lines[:, 3] - lines[:, 1] < .1) & (lines[:, 0] <= point[0])
                          & (lines[:, 2] >= point[0]), 1] - point[1]
            for side, gaps in enumerate((upright[upright > 0], -upright[upright <= 0],
                                         level[level > 0], -level[level <= 0])):
                if len(gaps):
                    frame[side] = min(3, np.log1p(gaps.min() / unit) / 1.5)
        return np.concatenate([shape, np.clip((point - centre) / unit, -5, 5) / 2, directions, frame])

    def neighbour_features(self, index):
        point = self.points[index]
        closest = np.argsort(np.hypot(*(self.points - point).T))[:40]
        others = [z for z in closest if self.inserts[z] != self.inserts[index]][:NEIGHBOURS]
        if not others:
            return np.zeros((0, NEIGHBOUR_FEATURES))
        return np.array([[*_log_scale((self.points[z] - point) / self.unit),
                          *(np.abs(self.points[z] - point) < .1 * self.unit),
                          *self.shapes[self.inserts[z]][1]] for z in others])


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
        if text.dxf_visible is not False and str(text.text or "").strip():
            texts[text.sheet_id].append(text)
    for item in project.primitives:
        if item["visible"] and item["layout_name"] == "Model" and item["bbox_min_x"] is not None:
            primitives[item["sheet_id"]].append(item)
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
        sheet = _SheetDrawing(sheet_ports, sheet_texts, primitives[sheet_id], wires[sheet_id])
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
    return _padded(rows)


def _padded(rows):
    count, width = len(rows["f"]), TEXTS + FAR_DEVICES
    features = np.zeros((count, width, TEXT_FEATURES), np.float32)
    mask = np.zeros((count, width), bool)
    neighbours = np.zeros((count, NEIGHBOURS, NEIGHBOUR_FEATURES), np.float32)
    neighbour_mask = np.zeros((count, NEIGHBOURS), bool)
    for row in range(count):
        features[row, :len(rows["f"][row])] = rows["f"][row]
        mask[row, :len(rows["f"][row])] = True
        neighbours[row, :len(rows["n"][row])] = rows["n"][row]
        neighbour_mask[row, :len(rows["n"][row])] = True
    return dict(f=features, mk=mask, p=np.array(rows["p"], np.float32).reshape(count, PORT_FEATURES),
                n=neighbours, nk=neighbour_mask, y=np.array(rows["y"], int).reshape(count, 3),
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
