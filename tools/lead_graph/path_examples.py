"""Build LOGGEN targets separately from the geometry-only candidate features."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict
from hashlib import sha256
import json
from math import dist, hypot, log1p
from pathlib import Path
import re
from statistics import median

from dwg_audit.audit.native_pin_binding import EXACT
from dwg_audit.report.physical_coverage import read_physical_coverage

from .dataset import projects, table
from .geometry import Stroke, WIRE, point_distance
from .path_search import Drawing


def geometric_field(start, end, unit, terminals, result, removed=frozenset()):
    """Rebuild all shortlists, ties and ranks after any endpoint removal."""
    if result.status != "complete":
        return dict(ids=[], features=[], nearest=None, cheapest=None, group=None)
    vx, vy = end[0] - start[0], end[1] - start[1]
    length = hypot(vx, vy) or 1.
    costs, near, ray, relative = {}, {}, {}, {}
    for k, p in terminals.items():
        if k in removed or dist(p, start) <= EXACT:
            continue
        x, y = (p[0] - end[0]) / unit, (p[1] - end[1]) / unit
        along = (x * vx + y * vy) / length
        across = abs(x * vy - y * vx) / length
        relative[k] = along, across
        near[k] = hypot(x, y)
        if along >= -.05:
            ray[k] = 4 * across + max(along, 0.)
        if k in result.hits:
            costs[k] = result.hits[k].cost

    def top(scores, n):
        ordered = sorted(scores, key=scores.get)
        if len(ordered) <= n:
            return ordered
        # Retain equal geometric scores together, never break ties by handle.
        return [k for k in ordered if scores[k] <= scores[ordered[n-1]]]

    def winner(scores):
        first = top(scores, 1)
        return first[0] if len(first) == 1 else None

    ids = list(dict.fromkeys(top(costs, 5) + top(near, 5) + top(ray, 4)))
    if len(ids) > 32:
        return dict(ids=[], features=[], nearest=None, cheapest=None, group=None)

    def rank(scores, k):
        if k not in scores:
            return 0.
        return 1 / (1 + sum(scores[j] < scores[k] for j in ids if j in scores))

    features = []
    for k in ids:
        path = result.hits.get(k)
        along, across = relative[k]
        f = [0.] * 11
        if path:
            f = [1., log1p(100 * path.gap), log1p(100 * path.largest), path.tees, path.crosses,
                 path.layers, len(path.steps) - 2, log1p(100 * path.terminal_gap),
                 log1p(100 * path.end_distance), float(path.middle), log1p(path.cost)]
        features.append([*f, log1p(near[k]), max(-20., min(along, 20.)) / 10, log1p(across),
                         float(along >= -.05 and across < .1), rank(costs, k), rank(near, k), rank(ray, k)])
    cheapest = winner(costs)
    return dict(ids=ids, features=features, nearest=winner(near), cheapest=cheapest,
                group=result.hits[cheapest].group() if cheapest else None)


def signature(field):
    # Translation, orientation, drawing names, text and order cannot identify a shape.
    shape = sorted(tuple(round(x, 2) for x in row) for row in field["features"])
    return sha256(json.dumps(shape).encode()).hexdigest()


def midpoint(a, b):
    return tuple((x + y) / 2 for x, y in zip(a[:2], b[:2]))


def page_geometry(lines, ports, unregistered, dots, outlines):
    wires, terminals, names = {}, {}, {}
    address = defaultdict(list)
    lengths, pins, strokes = {}, [], []
    symbols = set()
    for line in lines:
        a, b = (line.start_x, line.start_y), (line.end_x, line.end_y)
        if dist(a, b) > EXACT and not line.source_block_name:
            wires[line.handle] = (a, b, line.layer.upper() != "CONNECT")
    for p in ports:
        a, b = (p.start_x, p.start_y), (p.end_x, p.end_y)
        at = midpoint(a, b)
        pins.append(at)
        symbols.add(p.insert_handle)
        if (p.category in ("端子", "装置端子") and p.instance_path == "/" + p.insert_handle
                and json.loads(p.validation).get("definition_path") == p.instance_path and dist(a, b) > EXACT):
            terminals[p.record_id] = at
            names[p.record_id] = p.endpoint_identity
            address[p.insert_handle, p.port_number].append(p.record_id)
            lengths[p.record_id] = dist(a, b)
    for sym in unregistered:
        symbols.add(sym.insert_handle)
        for slot in json.loads(sym.termpoints):
            pins.append(midpoint(slot["a"], slot["b"]))
    for edge in outlines:
        if edge.parent_handle not in symbols:
            continue
        line = json.loads(edge.world_geometry_json)
        if "start" in line and "end" in line and dist(line["start"][:2], line["end"][:2]) > EXACT:
            strokes.append((line["start"][:2], line["end"][:2]))
    joints = [(d.x, d.y) for d in dots if json.loads(d.validation).get("visible_planar")]
    return Drawing(wires, terminals, pins, strokes, joints, median(lengths.values() or [1.]), spans=lengths), address, names


def source(wires, handles, targets):
    options = []
    for h in handles:
        a, b = wires[h][:2]
        for side, p in enumerate((a, b)):
            if any(point_distance(p, Stroke(WIRE, *wires[k])) <= EXACT for k in handles if k != h):
                continue
            options.append((any(dist(p, t) <= EXACT for t in targets), -dist(a, b), h, side))
    if options:
        return min(options, key=lambda x: x[:2])[2:]


def labels(records, drawing, address):
    owners = defaultdict(set)
    for r in records:
        r.handles = json.loads(r.wire_handles_json)
        for h in r.handles:
            owners[h].add(r.source_handle)
    for r in records:
        if not r.source_handle or any(h not in drawing.wires or len(owners[h]) != 1 for h in r.handles):
            continue
        root = source(drawing.wires, r.handles, drawing.terminals.values())
        if not root:
            continue
        h, side = root
        starts = drawing.wires[h][side]
        answers = [address.get((e["terminal_handle"], e["port_number"]), []) for e in json.loads(r.ends_json)]
        if any(len(ids) > 1 for ids in answers):
            continue
        targets = {k for ids in answers for k in ids if dist(drawing.terminals[k], starts) > EXACT}
        if targets:
            yield h, side, targets


def real_leads(folder):
    for item in read_physical_coverage(folder, kind="port", status="candidate"):
        trace = item.get("lead_trace") or {}
        d = item["candidate_decision"]
        if len(item["wire_contacts"]) != 1:
            continue
        hit, = item["wire_contacts"]
        targets = {p["port_id"] for p in (trace.get("cad") or {}).get("terminals", [])}
        if d["status"] == "supported" and d.get("lead", {}).get("version"):
            kind = "previous"
            targets = {trace["peer"]["port_id"]}
        elif (d["status"] != "review" or trace.get("comparison") in ("conflict", "agree")
              or d["reason"] in {"open_references", "competing_wire_records", "conflicting_pairs",
                                 "conflicting_references", "undeclared_branch", "route_reference_mismatch"}):
            continue
        elif (trace.get("geometry") or {}).get("direct_pin"):
            kind = "unnumbered"
        else:
            kind = "real" if targets else "unlabelled"
        yield item["file_id"], (hit["wire_handle"], hit["wire_side"], targets, kind, item["port_id"])


def collect(arg):
    (split, project, folder, files), output = arg
    cabinet = re.search(r"(?:^|[\\/])(GJ-\d+)\b", project)
    family = cabinet.group(1) if cabinet else "other"
    pending = defaultdict(list)
    for fid, row in real_leads(folder):
        pending[fid].append(row)
    records = table(folder, "sw_wire_routes", "source_handle wire_handles_json ends_json",
                    [("source_kind", "=", "LOGGEN")])
    lines = table(folder, "lines", "handle layer source_block_name start_x start_y end_x end_y",
                  [("dxf_visible", "=", True), ("source_entity_type", "=", "LINE")])
    ports = table(folder, "sw_ports", "record_id category insert_handle instance_path port_number "
                  "validation start_x start_y end_x end_y endpoint_identity")
    blocks = table(folder, "sw_unregistered_symb2", "insert_handle termpoints")
    dots = table(folder, "sw_connect_dots", "x y validation")
    outlines = table(folder, "primitive_segments", "parent_handle world_geometry_json", [
        ("visible", "=", True), ("layout_name", "=", "Model"), ("definition_name", "!=", ""),
        ("primitive_kind", "=", "LINE")])
    counts = Counter()
    with output.open("w", encoding="utf8") as stream:
        for fid in sorted(set(pending) | set(records)):
            drawing, address, names = page_geometry(lines[fid], ports[fid], blocks[fid], dots[fid], outlines[fid])
            cases = [(h, side, t, "loggen", None) for h, side, t in labels(records[fid], drawing, address)]
            for h, side, targets, kind, item in cases + pending[fid]:
                result = drawing.walk(h, side)
                wire = drawing.wires.get(h, ((0., 0.), (0., 0.)))
                args = wire[side], wire[1-side], drawing.unit, drawing.terminals, result
                field = geometric_field(*args)
                # Physical pin barriers stay in place. The removed terminals are
                # absent from every candidate pool, including nearest and ray.
                gone = geometric_field(*args, removed=targets) if targets else None
                strict = {k for k, path in result.hits.items() if not any(path.group())}
                cls = "ordinary" if strict == targets else "none" if not strict else "different"
                counts[kind] += 1
                counts[result.status] += 1
                row = dict(project=project, family=family, split=split, sha=files[fid]["sha256"],
                           file=fid, seed=h, side=side, kind=kind, item=item, targets=sorted(targets),
                           field=field, gone=gone, shape=signature(field), difficulty=cls, status=result.status)
                if kind != "loggen":
                    row["paths"] = {k: asdict(result.hits[k]) for k in field["ids"] if k in result.hits}
                    row["destinations"] = {k: names.get(k) for k in field["ids"]}
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n")
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    jobs = [(row, args.out / f"{n:03d}.jsonl") for n, row in enumerate(projects(args.root))]
    total = Counter()
    with ProcessPoolExecutor(args.workers) as pool:
        for n, counts in enumerate(pool.map(collect, jobs)):
            total.update(counts)
            print(n, total, flush=True)
