"""Local, blind human holdout. Never read responses or model outputs in training."""

import itertools
import json
import math
from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path
from statistics import median

from dwg_audit.report.physical_coverage import read_physical_coverage

from .dataset import projects, segment, table
from .geometry import DOT, FRAME, PORT, WIRE, Stroke, nearby, shape_key

REASONS = ("foreign_branch", "record_number_mismatch", "missing_record")


def local_data(folder):
    lines = table(
        folder,
        "lines",
        "handle start_x start_y end_x end_y source_block_name layer",
        [("dxf_visible", "=", True), ("source_entity_type", "=", "LINE")],
    )
    marks = table(
        folder,
        "sw_ports",
        "record_id instance_path insert_handle category port_number "
        "start_x start_y end_x end_y endpoint_identity validation",
    )
    primitives = table(
        folder,
        "primitive_segments",
        "world_geometry_json definition_name",
        [("primitive_kind", "=", "LINE"), ("visible", "=", True), ("layout_name", "=", "Model")],
    )
    texts = table(
        folder, "texts", "normalized_text insert_x insert_y height rotation_deg", [("dxf_visible", "=", True)]
    )
    dots = table(folder, "sw_connect_dots", "x y validation")
    return lines, marks, primitives, texts, dots


def rounded(p):
    return [round(x, 5) for x in p]


def candidate(item, file, root, scene):
    f = item["file_id"]
    lines, marks, primitives, texts, dots = scene
    (hit,) = item["wire_contacts"]
    h = hit["wire_handle"]
    (seed,) = [segment(l, WIRE, 0) for l in lines[f] if not l.source_block_name and l.handle == h]
    a, b = (seed.a, seed.b) if hit["wire_side"] == 0 else (seed.b, seed.a)
    terminals = [
        (segment(m, PORT, 2), m)
        for m in marks[f]
        if m.category in ("端子", "装置端子")
        and m.instance_path == "/" + m.insert_handle
        and json.loads(m.validation).get("definition_path") == m.instance_path
    ]
    unit = median([math.dist(t.a, t.b) for t, m in terminals] or [1.0])
    context = [seed]
    wire, body, targets, labels, points = [], [], [], [], []
    for l in lines[f]:
        if l.source_block_name:
            continue
        s = segment(l, WIRE, 0)
        if l.handle != h and nearby(seed, s, 6 * unit):
            context.append(s)
        if nearby(seed, s, 55 * unit) and l.layer.upper() == "CONNECT":
            wire.append(rounded(s.a + s.b))
    for p in primitives[f]:
        g = json.loads(p.world_geometry_json)
        s = Stroke(FRAME, tuple(g["start"][:2]), tuple(g["end"][:2]), 2)
        if p.definition_name and nearby(seed, s, 5 * unit):
            context.append(s)
        if nearby(seed, s, 55 * unit):
            body.append(rounded(s.a + s.b))
    for t, m in terminals:
        if nearby(seed, t, 6 * unit):
            context.append(t)
        if nearby(seed, t, 55 * unit):
            targets.append([*rounded(t.mid), m.endpoint_identity or "", m.insert_handle, m.port_number])
    for t in texts[f]:
        pt = (t.insert_x, t.insert_y)
        if (
            t.normalized_text
            and len(t.normalized_text) <= 32
            and nearby(seed, Stroke(DOT, pt, pt, 0), 55 * unit)
        ):
            labels.append([*rounded(pt), t.normalized_text, round(t.height or 1.8, 3), t.rotation_deg or 0])
    for d in dots[f]:
        p = (d.x, d.y)
        if json.loads(d.validation).get("visible_planar") and nearby(seed, Stroke(DOT, p, p, 0), 55 * unit):
            points.append(rounded(p))
    pin = item["pin_binding"]["local_number"]
    uid = sha256(str((file["sha256"], h, hit["wire_side"], item["insert_handle"], pin)).encode()).hexdigest()
    shape = sha256(repr(shape_key(context)).encode()).hexdigest()
    return {
        "id": uid,
        "shape": shape,
        "project": str(Path(root).relative_to(next(p for p in Path(root).parents if p.name == "test")))
        if any(p.name == "test" for p in Path(root).parents)
        else Path(root).name,
        "filename": file["filename"],
        "sha256": file["sha256"],
        "sheet": item["sheet_id"],
        "symbol": item["definition"],
        "pin": pin,
        "insert": item["insert_handle"],
        "wire": h,
        "reason": item["candidate_decision"]["reason"],
        "start": rounded(a),
        "end": rounded(b),
        "unit": unit,
        "lines": wire,
        "body": body,
        "labels": labels,
        "targets": targets,
        "dots": points,
    }


def sample(root):
    sources = list(projects(root))
    training = {
        file["sha256"] for split, _, _, files in sources if split == "train" for file in files.values()
    }
    groups = defaultdict(dict)
    for split, path, folder, files in sources:
        if split not in {"A", "B"}:
            continue
        scene = None
        for item in read_physical_coverage(folder, kind="port", status="candidate"):
            reason = item["candidate_decision"]["reason"]
            file = files[item["file_id"]]
            if reason not in REASONS or file["sha256"] in training:
                continue
            if scene is None:
                scene = local_data(folder)
            row = candidate(item, file, path, scene)
            group = (path, row["symbol"], row["pin"], reason)
            groups[group].setdefault(row["shape"], row)
    chosen = {}
    counts = Counter()
    # Prefer larger groups within each cause, then redistribute any unused places.
    for balanced in (True, False):
        while len(chosen) < 60:
            options = [
                (len(set(g) - chosen.keys()), k)
                for k, g in groups.items()
                if not balanced or counts[k[-1]] < 20
            ]
            if not options or max(options)[0] == 0:
                break
            _, key = max(options)
            for shape, row in sorted(groups[key].items()):
                if shape not in chosen and len(chosen) < 60 and (not balanced or counts[key[-1]] < 20):
                    chosen[shape] = row
                    counts[key[-1]] += 1
    results = sorted(
        chosen.values(),
        key=lambda r: (r["reason"], r["project"], r["symbol"], r["pin"], r["sheet"], r["wire"]),
    )

    def key(r):
        return r["project"], r["symbol"], r["pin"], r["reason"]

    return [list(g) for _, g in itertools.groupby(results, key=key)]


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("findings", type=Path)
    parser.add_argument("html", type=Path)
    args = parser.parse_args()
    groups = sample(args.findings)
    print(len(groups), Counter(r["reason"] for group in groups for r in group))
    payload = json.dumps(groups, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    template = Path(__file__).with_name("review.html").read_text(encoding="utf8")
    args.html.write_text(template.replace("/* HOLDOUT */[]", payload), encoding="utf8")
