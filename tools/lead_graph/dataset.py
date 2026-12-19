"""Offline LOGGEN supervision. Use production findings from unmodified DWGs."""

import argparse
import json
import math
import re
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import median
from types import SimpleNamespace

import pyarrow.parquet as pq

from dwg_audit.terminal_lead_ranker import LeadLayout

from .geometry import (
    DOT,
    EPS,
    FRAME,
    PORT,
    WIRE,
    Stroke,
    delta,
    nearby,
    point_distance,
    relation,
    shape_key,
)


def split(path):
    found = re.search(r"(?:^|[\\/])GJ-(\d+)\b", path)
    return {
        "75": "train",
        "76": "train",
        "80": "train",
        "85": "train",
        "74": "val",
        "73": "A",
        "79": "A",
        "81": "A",
    }.get(found[1] if found else "", "B")


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def table(folder, name, columns, filters=None):
    file = folder / (name + ".parquet")
    by_page = defaultdict(list)
    if file.exists():
        for row in pq.read_table(file, columns=["file_id", *columns.split()], filters=filters).to_pylist():
            by_page[row.pop("file_id")].append(SimpleNamespace(**row))
    return by_page


def projects(root):
    for manifest in sorted(root.rglob("manifest.json")):
        files = read(manifest)["source_files"]
        if not files or not (manifest.parent / "findings" / "sw_wire_routes.parquet").exists():
            continue
        path = str(Path(files[0]["path"]).parent)
        yield split(path), path, manifest.parent / "findings", {r["file_id"]: r for r in files}


def segment(row, kind, layer):
    return Stroke(kind, (row.start_x, row.start_y), (row.end_x, row.end_y), layer)


def pages(folder, *, multiline=True):
    routes = table(
        folder,
        "sw_wire_routes",
        "sheet_id source_handle wire_handles_json ends_json",
        [("source_kind", "=", "LOGGEN")],
    )
    lines = table(
        folder,
        "lines",
        "handle layer source_block_name start_x start_y end_x end_y",
        [("dxf_visible", "=", True), ("source_entity_type", "=", "LINE")],
    )
    dots = table(folder, "sw_connect_dots", "x y validation")
    ports = table(
        folder,
        "sw_ports",
        "sheet_id record_id category insert_handle instance_path port_number "
        "validation start_x start_y end_x end_y",
    )
    bounds = table(
        folder,
        "primitive_segments",
        "world_geometry_json",
        [
            ("primitive_kind", "=", "LINE"),
            ("visible", "=", True),
            ("layout_name", "=", "Model"),
            ("definition_name", "!=", ""),
        ],
    )
    for file_id, records in routes.items():
        for record in records:
            record.handles = json.loads(record.wire_handles_json)
        if multiline and not any(len(r.handles) > 1 for r in records):
            continue
        yield file_id, records, lines[file_id], dots[file_id], ports[file_id], bounds[file_id]


class Page:
    def __init__(self, file_id, records, lines, dots, ports, bounds):
        self.scope = (file_id, records[0].sheet_id)
        self.wires = {
            l.handle: segment(l, WIRE, int(l.layer.upper() != "CONNECT"))
            for l in lines
            if not l.source_block_name
        }
        self.context = {h: s for h, s in self.wires.items() if s.layer == 0}
        self.dots = [
            Stroke(DOT, (d.x, d.y), (d.x, d.y), 0)
            for d in dots
            if json.loads(d.validation).get("visible_planar")
        ]
        self.frames = []
        for edge in bounds:
            data = json.loads(edge.world_geometry_json)
            if abs(data["start"][2]) + abs(data["end"][2]) <= EPS:
                self.frames.append(Stroke(FRAME, tuple(data["start"][:2]), tuple(data["end"][:2]), 2))
        self.address = defaultdict(list)
        self.ports = {}
        for p in ports:
            p.file_id = file_id
            p.validation = json.loads(p.validation)
            if (
                p.category in ("端子", "装置端子")
                and p.instance_path == "/" + p.insert_handle
                and p.validation.get("definition_path") == p.instance_path
            ):
                marker = segment(p, PORT, 2)
                if math.dist(marker.a, marker.b) > EPS:
                    self.ports[p.record_id] = marker
                    self.address[p.insert_handle, p.port_number].append(p.record_id)
        self.unit = median([math.dist(s.a, s.b) for s in self.ports.values()] or [1.0])
        self.layout = LeadLayout(ports)
        membership = defaultdict(set)
        for record in records:
            for handle in record.handles:
                membership[handle].add(record.source_handle)
        self.owners = {h: next(iter(ids)) for h, ids in membership.items() if len(ids) == 1}
        self.neighbors = {}

    def context_for(self, handle, side):
        # Grow the field without access to membership, target IDs or port declarations.
        seed = self.wires[handle]
        if side:
            seed = Stroke(WIRE, seed.b, seed.a, seed.layer)
        wires = {handle: seed}
        front = [handle]
        for _ in range(6):
            nxt = []
            for h in front:
                if h not in self.neighbors:
                    s = self.wires[h]
                    self.neighbors[h] = [
                        k
                        for k, t in self.context.items()
                        if k != h
                        and nearby(s, t, 1.25 * self.unit)
                        and relation(s, t, EPS * self.unit)[1] <= 1.25 * self.unit
                    ]
                nxt.extend(k for k in self.neighbors[h] if k not in wires)
            front = list(dict.fromkeys(nxt))[: max(0, 32 - len(wires))]
            wires.update((h, self.context[h]) for h in front)
            if not front:
                break
        ends = [p for s in wires.values() for p in (s.a, s.b)]

        def distance(p):
            return min(math.dist(p, a) for a in ends)

        ports = sorted(
            (
                (distance(s.mid), k)
                for k, s in self.ports.items()
                if math.dist(seed.a, s.mid) > EPS * self.unit
            ),
            key=lambda a: a[0],
        )[:24]
        dots = [
            d for d in self.dots if any(point_distance(d.a, s) <= 0.1 * self.unit for s in wires.values())
        ]
        frames = sorted(
            (s for s in self.frames if nearby(s, seed, 4 * self.unit)),
            key=lambda s: point_distance(seed.a, s),
        )[:8]
        ids = [k for _, k in ports]
        nodes = [*wires.values(), *(self.ports[k] for k in ids), *dots, *frames]
        return nodes, list(wires), {k: i + len(wires) for i, k in enumerate(ids)}

    def source(self, handles):
        # Pick one exposed endpoint per record. Prefer an unmarked source.
        options = []
        for h in handles:
            s = self.wires[h]
            for side, p in enumerate((s.a, s.b)):
                if any(point_distance(p, self.wires[k]) <= EPS * self.unit for k in handles if k != h):
                    continue
                marked = any(math.dist(p, t.mid) <= EPS * self.unit for t in self.ports.values())
                options.append((marked, -math.dist(s.a, s.b), h, side))
        if options:
            return min(options, key=lambda v: v[:2])[2:]

    def query(self, record, project, file_id, shape):
        handles = record.handles
        if not record.source_handle or any(self.owners.get(h) != record.source_handle for h in handles):
            return "ambiguous_owner"
        root = self.source(handles)
        if not root:
            return "no_leaf"
        nodes, wires, candidates = self.context_for(*root)
        seed = nodes[0]
        declared = set()
        for end in json.loads(record.ends_json):
            matches = self.address.get((end["terminal_handle"], end["port_number"]), [])
            if len(matches) == 1:
                marker = self.ports[matches[0]]
                if math.dist(marker.mid, seed.a) > EPS * self.unit:
                    declared.add(matches[0])
            elif len(matches) > 1:
                return "ambiguous_terminal"
        if not declared:
            return "no_registered_target"
        if not declared.issubset(candidates):
            return "target_outside_field"
        # No positive route supervision over a physical break. Connected components
        # here are only for checking the labels, never passed to the encoder.
        reachable = {root[0]}
        while True:
            more = {
                h
                for h in handles
                if h not in reachable
                and any(relation(self.wires[h], self.wires[k], EPS * self.unit)[0] <= 2 for k in reachable)
            }
            if not more:
                break
            reachable.update(more)
        if any(
            not any(relation(self.wires[h], self.ports[key], EPS * self.unit)[0] == 0 for h in reachable)
            for key in declared
        ):
            return "unproven_contact"
        membership = [self.owners.get(h) for h in wires]
        numeric = {k: i for i, k in enumerate(dict.fromkeys(membership)) if k is not None}
        field = self.layout.field(self.scope, seed.a, delta(seed.b, seed.a))
        return {
            "project": project,
            "file": file_id,
            "shape": shape,
            "root": root,
            "unit": self.unit,
            "nodes": [[s.kind, s.a, s.b, s.layer] for s in nodes],
            "owners": [numeric.get(k) for k in membership],
            "target": sorted(candidates[k] for k in declared),
            "direction": ([candidates.get(k, -1) for k in field.ids], field.features) if field else None,
        }


def extract(root, out):
    out.mkdir(parents=True, exist_ok=True)
    sources = list(projects(root))
    training = {item["sha256"] for s, _, _, files in sources if s == "train" for item in files.values()}
    stats = defaultdict(Counter)
    shapes = defaultdict(set)
    streams = {s: (out / (s + ".jsonl")).open("w", encoding="utf8") for s in ("train", "val", "A", "B")}
    try:
        for project, (split_name, path, folder, files) in enumerate(sources):
            c = stats[split_name]
            c["projects"] += 1
            excluded = {k for k, v in files.items() if split_name != "train" and v["sha256"] in training}
            c["duplicate_dwg"] += len(excluded)
            for file_id, records, *args in pages(folder):
                page = Page(file_id, records, *args)
                for r in records:
                    if len(r.handles) < 2:
                        continue
                    c["raw"] += 1
                    if file_id in excluded:
                        c["duplicate_record"] += 1
                        continue
                    shape = sha256(repr(shape_key([page.wires[h] for h in r.handles])).encode()).hexdigest()
                    shapes[split_name].add(shape)
                    row = page.query(r, project, file_id, shape)
                    if isinstance(row, str):
                        c[row] += 1
                        row = {"project": project, "file": file_id, "shape": shape, "excluded": row}
                    else:
                        c["labeled"] += 1
                    streams[split_name].write(json.dumps(row, separators=(",", ":")) + "\n")
    finally:
        for stream in streams.values():
            stream.close()
    for s, counts in stats.items():
        counts.update(shapes=len(shapes[s]), seen=len(shapes[s] & shapes["train"]))
    (out / "counts.json").write_text(json.dumps(stats), encoding="utf8")
    print(dict(stats))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    extract(args.root, args.out)
