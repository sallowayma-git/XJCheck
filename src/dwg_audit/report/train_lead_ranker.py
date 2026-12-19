"""Offline training from uniquely registered native wire ends on real drawings.

Supply three disjoint lists of findings directories and a common design family
root. Each child of that root belongs to one split. No reviews, model outputs
or inferred branch routes can become labels for this expert.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq

from dwg_audit.audit.cross_page_native_targets import _verified_terminal
from dwg_audit.report.train_terminal_ranker import check_families, fit_network
from dwg_audit.terminal_label_ranker import EXACT
from dwg_audit.terminal_lead_ranker import (
    FEATURES, SCHEMA, SUPERVISION, Field, LeadLayout, bundled_model, compare_lead, decode_model,
)


@dataclass(frozen=True, slots=True)
class Example:
    field: Field
    target: int

    @property
    def features(self):
        return self.field.features


def observations(ports, lines, routes, nonplanar):
    layout = LeadLayout(ports)
    by_id, by_line, claims, by_wire = (defaultdict(list) for _ in range(4))
    for port in ports:
        scope = port.file_id, port.sheet_id
        by_id[*scope, port.record_id].append(port)
        for hit in port.wire_contacts:
            claims[*scope, hit["wire_handle"], hit["wire_side"]].append(port)
    for line in lines:
        if (line.source_entity_type == "LINE" and line.dxf_visible is True and not line.source_block_name
                and (line.file_id, line.handle) not in nonplanar
                and (line.layer.upper() == "CONNECT" or line.native_wire_style)):
            by_line[line.file_id, line.sheet_id, line.handle].append(line)
    for route in routes:
        if route.source_kind == "LOGGEN":
            for handle in json.loads(route.wire_handles_json or "[]"):
                by_wire[route.file_id, route.sheet_id, handle].append(route)
    for key, records in sorted(by_wire.items()):
        if len(records) != 1 or len(by_line[key]) != 1:
            continue
        route, = records
        if (not route.source_handle or route.end_count not in (1, 2)
                or json.loads(route.wire_handles_json) != [key[2]]):
            continue
        line, = by_line[key]
        ends = (line.start_x, line.start_y), (line.end_x, line.end_y)
        if math.dist(*ends) <= 2 * EXACT:
            continue
        declared = json.loads(route.ends_json)
        if len(declared) != route.end_count:
            continue
        for end in declared:
            ids = end.get("port_ids")
            if (not ids or len(ids) != 1 or end.get("identity_source") != "sw_port"
                    or end.get("status") != "resolved" or end.get("file_id") != key[0]
                    or not end.get("device") or not end.get("seq")
                    or end["device"] + end["seq"] != end.get("identity")):
                continue
            matches = by_id[*key[:2], ids[0]]
            if len(matches) != 1:
                continue
            p = matches[0]
            if (not _verified_terminal(p) or p.endpoint_identity != end["identity"]
                    or p.insert_handle != end.get("terminal_handle") or p.port_number != end.get("port_number")
                    or p.category != end.get("category")):
                continue
            mid = ((p.start_x + p.end_x) / 2, (p.start_y + p.end_y) / 2)
            hits = [h for h in p.wire_contacts if h["wire_handle"] == key[2]]
            if len(hits) != 1:
                continue
            hit, = hits
            side = hit["wire_side"]
            if (side not in (0, 1) or claims[*key, side] != [p] or math.dist(mid, ends[side]) > EXACT
                    or math.dist((hit["x"], hit["y"]), ends[side]) > EXACT):
                continue
            start = ends[1 - side]
            field = layout.field(key[:2], start, tuple(b - a for a, b in zip(start, ends[side])))
            if field and len(field.ids) >= 2 and len(set(field.ids)) == len(field.ids) and p.record_id in field.ids:
                yield Example(field, field.ids.index(p.record_id))


def load(path):
    def records(name, columns, encoded=()):
        for row in pq.read_table(path / (name + ".parquet"), columns=columns.split()).to_pylist():
            for key in encoded:
                if isinstance(row[key], str):
                    row[key] = json.loads(row[key])
            yield SimpleNamespace(**row)

    meta = json.loads((path / "findings.json").read_text(encoding="utf-8"))
    if meta["analysis_status"] != "COMPLETE" or meta.get("incomplete_page_count"):
        raise ValueError("Training requires complete drawings")
    sources = {s.file_id: s.sha256 for s in records("source_files", "file_id sha256 ext") if s.ext.lower() == ".dwg"}
    primitives = pq.read_table(path / "primitive_segments.parquet",
        columns=["file_id", "entity_handle", "world_geometry_json"],
        filters=[("source_entity_type", "=", "LINE"), ("nested_path", "=", "")])
    nonplanar = set()
    for row in primitives.to_pylist():
        geom = json.loads(row["world_geometry_json"])
        if any(abs(geom[k][2]) > EXACT for k in ("start", "end")):
            nonplanar.add((row["file_id"], row["entity_handle"]))
    ports = list(records("sw_ports",
        "file_id sheet_id record_id project_id validation reason_codes instance_path insert_handle port_number "
        "category start_x start_y end_x end_y endpoint_identity pin wire_contacts",
        ("validation", "reason_codes", "pin", "wire_contacts")))
    if not all(sources.values()) or any(p.file_id not in sources or p.project_id != meta["project_id"] for p in ports):
        raise ValueError("Missing source drawing or mixed projects")
    lines = records("lines", "file_id sheet_id source_entity_type dxf_visible source_block_name handle "
                    "native_wire_style layer start_x start_y end_x end_y")
    routes = records("sw_wire_routes", "file_id sheet_id source_kind source_handle end_count wire_handles_json ends_json")
    return meta["project_id"], set(sources.values()), list(observations(ports, lines, routes, nonplanar))


def split_data(splits, root):
    check_families(splits, root)
    projects, hashes, result = set(), set(), []
    for paths in splits:
        observations, cohort = [], set()
        for path in paths:
            project, sources, examples = load(path)
            if sources & hashes or project in projects:
                raise ValueError("Duplicate drawing or project in lead training")
            cohort.add(project)
            hashes.update(sources)
            observations.extend(examples)
        if not observations:
            raise ValueError("Empty split")
        projects.update(cohort)
        result.append(observations)
    return result


def signature(example):
    return tuple(sorted(tuple(round(v, 4) for v in f) for f in example.features))


def unique_examples(examples):
    rows, inconsistent = {}, set()
    for example in examples:
        key = signature(example)
        target = tuple(round(v, 4) for v in example.features[example.target])
        old, _ = rows.setdefault(key, (target, example))
        if old != target or key.count(target) > 1:
            inconsistent.add(key)
    return [row for key, (_, row) in rows.items() if key not in inconsistent], len(inconsistent)


def fit(train, validation, seed=1729):
    return fit_network(train, validation, seed=seed, width=8, epochs=100, schema=SCHEMA,
                       features=FEATURES, supervision=SUPERVISION, prefix="TLP-1.")


def evaluate(rows, model):
    totals = Counter(total=len(rows))
    for row in rows:
        check = compare_lead(model, row.field, row.field.ids[row.target])
        totals[check["status"]] += 1
        # Nearest point to the visible start of the lead, with the end withheld.
        dist = [math.hypot(f[0] * 72, f[1] * 12) for f in row.features]
        totals["nearest_unique_correct"] += all(dist[row.target] + 1e-8 < d
                                                 for i, d in enumerate(dist) if i != row.target)
    return dict(totals)


def serialize(model):
    raw = json.dumps(model, allow_nan=False, separators=(",", ":"), sort_keys=True)
    digest = sha256(raw.encode()).hexdigest()
    decode_model(raw, digest)
    return ('"""Generated by dwg_audit.report.train_lead_ranker. Numeric weights only."""\n'
            f'SHA256 = "{digest}"\nMODEL = {raw!r}\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for split in ("train", "validation", "test"):
        parser.add_argument("--" + split, required=split != "test", nargs="+", type=Path)
    parser.add_argument("--family-root", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path)
    mode.add_argument("--evaluate-bundled", action="store_true")
    args = parser.parse_args()
    splits = [args.train, args.validation]
    if args.test:
        splits.append(args.test)
    train, validation, *test = split_data(splits, args.family_root)
    examples, ambiguous = unique_examples(train)
    development, _ = unique_examples(validation)
    model = bundled_model() if args.evaluate_bundled else fit(examples, development)
    metrics = dict(version=model["version"], templates=len(examples), ambiguous=ambiguous,
                   train=evaluate(train, model), validation=evaluate(validation, model))
    if test:
        seen = {signature(g) for g in train + validation}
        metrics.update(test=evaluate(test[0], model),
                       unseen=evaluate([g for g in test[0] if signature(g) not in seen], model))
    if args.output:
        args.output.write_text(serialize(model), encoding="utf-8", newline="\n")
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
