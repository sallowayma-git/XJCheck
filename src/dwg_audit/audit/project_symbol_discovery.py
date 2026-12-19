"""Find physical port candidates using project-local geometry and approved definitions."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass

from shapely.geometry import LineString, Point, box
from shapely.strtree import STRtree

from dwg_audit.audit.symbol_dependency_artifacts import build_symbol_dependency_artifacts
from dwg_audit.audit.symbol_port_shadow import (
    _eligible_ports,
    _matmul_direction,
    _matmul_point,
    _parse_transform,
)
from dwg_audit.audit.symbol_registry import definition_fingerprint_from_children


# Exact contact up to drawing-unit rounding. V1 label/line bridging uses a larger tolerance.
CONTACT_TOL = 0.02
ALIGNMENT = 0.99
MIN_PEERS = 2
TEXT_TYPES = {"TEXT", "MTEXT", "ATTRIB", "ATTDEF"}


@dataclass(slots=True)
class _Lead:
    primitive: object
    local: tuple
    world: tuple


@dataclass(slots=True)
class _Slot:
    key: tuple
    lead: _Lead
    side: int
    body_size: tuple[float, float]
    body_segment_count: int

    @property
    def point(self):
        return self.lead.world[self.side]


def _subtract(a, b):
    return a[0] - b[0], a[1] - b[1]


def _aligned(first, second):
    length = math.hypot(*first) * math.hypot(*second)
    return length > 0 and math.sumprod(first, second) >= ALIGNMENT * length


def _segment(payload):
    geometry = json.loads(payload)
    coordinates = geometry.get("start"), geometry.get("end")
    if any(not value or len(value) != 3 or not all(map(math.isfinite, value)) for value in coordinates):
        return None
    if any(abs(point[2]) > CONTACT_TOL for point in coordinates):
        return None
    points = tuple(tuple(point[:2]) for point in coordinates)
    return points if math.dist(*points) > CONTACT_TOL else None


def _signature(leads):
    """Match the body after normalizing the definition origin and line representation."""
    points = [point for lead in leads for point in lead.local]
    origin = tuple(map(min, zip(*points)))
    width, height = (max(values) - minimum for values, minimum in zip(zip(*points), origin))
    if min(width, height) <= CONTACT_TOL:
        return None, []

    def normalized(point):
        return tuple(round(value, 4) for value in _subtract(point, origin))

    signature = tuple(sorted(tuple(sorted(map(normalized, lead.local))) for lead in leads))
    # Only train on exposed ends of an actual lead. Perimeter-edge corners and
    # crossings cannot become slots merely because a wire ends nearby.
    slots = []
    for lead in leads:
        for side, point in enumerate(lead.local):
            other = lead.local[1 - side]
            outward = _subtract(point, other)
            along = math.hypot(*outward)
            if any(math.sumprod(outward, _subtract(q, point)) > CONTACT_TOL * along for q in points):
                continue
            if sum(math.dist(q, point) <= CONTACT_TOL for q in points) != 1:
                continue
            slots.append(_Slot((normalized(point), normalized(other)), lead, side, (width, height), len(leads)))
    if not slots:
        return None, []
    return signature, slots


class _PageGeometry:
    def __init__(self, rows, ports):
        self.lines = []
        for row in rows:
            if row.visible and row.primitive_kind == "LINE":
                segment = _segment(row.world_geometry_json)
                if segment:
                    self.lines.append((row, segment))
        self.tree = STRtree([LineString(segment) for _, segment in self.lines])
        self.known = [(port, geometry) for port in ports if (geometry := _port_geometry(port)) is not None]
        self.port_tree = STRtree([geometry for _, geometry in self.known])

    def contacts(self, instance, slot):
        point = slot.point
        x, y = point
        local_body = slot.lead.primitive
        outward = _subtract(point, slot.lead.world[1 - slot.side])
        query = box(x - CONTACT_TOL, y - CONTACT_TOL, x + CONTACT_TOL, y + CONTACT_TOL)
        position = Point(point)
        wires, competitors = [], []
        for index in self.port_tree.query(query):
            port, geometry = self.known[index]
            if _known_root(port) != _instance_root(instance) and geometry.distance(position) <= CONTACT_TOL:
                competitors.append({"file_id": port.get("file_id"), "sheet_id": port.get("sheet_id"),
                                    "instance_path": port.get("instance_path"),
                                    "physical_port_id": port.get("port_id"), "handle": port.get("marker_handle")})
        for index in self.tree.query(query):
            row, segment = self.lines[index]
            if row is local_body or self.tree.geometries[index].distance(position) > CONTACT_TOL:
                continue
            if row.parent_handle is not None:
                competitors.append(_primitive_ref(row))
                continue
            side = 0 if math.dist(segment[0], point) <= CONTACT_TOL else 1
            if math.dist(segment[side], point) > CONTACT_TOL:
                competitors.append(_primitive_ref(row))
                continue
            if not _aligned(outward, _subtract(segment[1 - side], segment[side])):
                competitors.append(_primitive_ref(row))
                continue
            wires.append({
                **_primitive_ref(row), "wire_handle": row.entity_handle, "wire_side": side,
                "x": segment[side][0], "y": segment[side][1],
            })
        if competitors or len(wires) > 1:
            return "TARGET_WIRE_AMBIGUOUS", [], competitors + wires
        if not wires:
            return "TARGET_WIRE_UNOBSERVED", [], []
        return "TARGET_WIRE_GEOMETRY_VERIFIED", wires, []


def _primitive_ref(row):
    return {"file_id": row.file_id, "sheet_id": row.sheet_id, "handle": row.entity_handle,
            "primitive_id": row.primitive_id, "segment_index": row.segment_index}


def _owner(row):
    return row.file_id, row.sheet_id, row.nested_path


def _known_root(port):
    # The primitive normalizer uses Name[handle]; the native extractor uses /handle.
    path, child_separator, _ = str(port.get("instance_path") or "").strip("/").partition("/")
    match = re.search(r"(?:\[([0-9a-fA-F]+)\]|^([0-9a-fA-F]+))$", path)
    if match:
        handle = (match[1] or match[2]).upper()
        if not child_separator or handle == str(port.get("insert_handle") or "").upper():
            return port.get("file_id"), port.get("sheet_id"), handle
    return None


def _instance_root(instance):
    return instance.file_id, instance.sheet_id, instance.entity_handle.upper()


def _port_geometry(port):
    coordinates = port.get("coordinates") or ()
    if not coordinates or not all(len(point) == 2 for point in coordinates):
        return None
    return LineString(coordinates) if len(coordinates) >= 2 else Point(coordinates[0])


def _ports_on_slot(point, ports):
    position = Point(point)
    for port in ports:
        geometry = _port_geometry(port)
        if (geometry is not None and geometry.distance(position) <= CONTACT_TOL) or any(
                math.dist((wire["x"], wire["y"]), point) <= CONTACT_TOL
                for wire in port.get("wire_contacts", ()) if wire.get("x") is not None and wire.get("y") is not None):
            yield port


def _within_scope(point, page):
    bbox = page.audit_area_bbox
    return bbox is None or (bbox[0] <= point[0] <= bbox[2] and bbox[1] <= point[1] <= bbox[3])


def _registered_slots(instance, rows, slots, registered):
    if not registered:
        return [], False
    fields = ("source_entity_type", "primitive_kind", "layer", "linetype", "local_geometry_json")
    fingerprint = definition_fingerprint_from_children([
        {key: getattr(row, key) for key in fields} for row in rows
    ])
    definitions = registered.get(fingerprint, ())
    if len(definitions) != 1:
        return [], bool(definitions)
    library_symbol, ports, path = definitions[0]
    transform, _ = _parse_transform(instance.transform_json)
    if transform is None or not all(map(math.isfinite, (cell for row in transform for cell in row))):
        return [], True
    result = []
    for port in ports:
        point = _matmul_point(transform, port.local_position)
        direction = _matmul_direction(transform, port.outward_direction)
        if abs(point[2]) > CONTACT_TOL or abs(direction[2]) > CONTACT_TOL:
            continue
        matches = [slot for slot in slots if math.dist(slot.point, point[:2]) <= CONTACT_TOL
                   and _aligned(direction[:2], _subtract(slot.point, slot.lead.world[1 - slot.side]))]
        if len(matches) == 1:
            result.append((matches[0], {
                "library_path": path, "definition_fingerprint": fingerprint,
                "symbol_family": library_symbol.identity.family, "symbol_version": library_symbol.identity.version,
                "registered_port_id": port.port_id, "source_ids": list(port.source_ids),
            }))
    counts = defaultdict(int)
    for slot, _ in result:
        counts[slot.key] += 1
    return [(slot, source) for slot, source in result if counts[slot.key] == 1], True


def _approved_definitions(project_id, config):
    bundle = build_symbol_dependency_artifacts([], project_id=project_id, config=config)
    result = defaultdict(dict)
    if not bundle.validation.valid or bundle.load_issues:
        return {}
    for symbol, port in _eligible_ports(bundle.library):
        if port.port_type in {"MECHANICAL", "UNKNOWN"}:
            continue
        by_identity = result[symbol.identity.fingerprint.casefold()]
        _, ports, _ = by_identity.setdefault(symbol.identity.key, (symbol, [], bundle.source_path))
        ports.append(port)
    return {key: tuple(by_identity.values()) for key, by_identity in result.items()}


def discover_project_symbol_ports(project_id, pages, primitive_segments, *, known_ports=(), config=None):
    """Collect review candidates. The target is held out of its own repeated-slot evidence."""
    page_map = {(page.file_id, page.sheet_id): page for page in pages}
    by_page, children, inserts = defaultdict(list), defaultdict(list), {}
    known, known_by_page = defaultdict(list), defaultdict(list)
    duplicate_inserts = set()
    for row in primitive_segments:
        if (row.file_id, row.sheet_id) not in page_map:
            continue
        by_page[(row.file_id, row.sheet_id)].append(row)
        if row.primitive_kind == "INSERT" and row.parent_handle is None and row.visible:
            key = _owner(row)
            if key in inserts:
                duplicate_inserts.add(key)
            inserts[key] = row
        elif row.parent_handle:
            # The insert record path includes itself. Register nested inserts as
            # unsupported children on their parent's path.
            path = row.nested_path.rpartition("/")[0] if row.primitive_kind == "INSERT" else row.nested_path
            children[(row.file_id, row.sheet_id, path)].append(row)
    for port in known_ports:
        known[_known_root(port)].append(port)
        known_by_page[(port.get("file_id"), port.get("sheet_id"))].append(port)

    registered = _approved_definitions(project_id, config)
    geometries, families, candidates = {}, defaultdict(list), []
    for key, instance in sorted(inserts.items()):
        rows = children[key]
        if key in duplicate_inserts or not rows:
            continue
        body = [row for row in rows if row.visible and row.source_entity_type not in TEXT_TYPES]
        if not body or any(row.primitive_kind != "LINE" for row in body):
            continue
        leads = []
        for row in body:
            local, world = _segment(row.local_geometry_json), _segment(row.world_geometry_json)
            if local is not None and world is not None:
                leads.append(_Lead(row, local, world))
        if len(leads) < 2 or len(leads) != len(body):
            continue
        signature, slots = _signature(leads)
        if signature is None:
            continue
        slots = [slot for slot in slots if _within_scope(slot.point, page_map[key[:2]])]
        library_slots, registered_match = _registered_slots(instance, rows, slots, registered)
        if registered_match:
            candidates.extend((instance, slot, source, []) for slot, source in library_slots)
        else:
            for slot in slots:
                families[(signature, slot.key)].append((instance, slot))

    def verify(instance, slot):
        key = _owner(instance)[:2]
        if key not in geometries:
            geometries[key] = _PageGeometry(by_page[key], known_by_page[key])
        return geometries[key].contacts(instance, slot)

    for family, subjects in sorted(families.items()):
        if len(subjects) <= MIN_PEERS:
            continue
        observed = []
        for instance, slot in subjects:
            validation, wires, _ = verify(instance, slot)
            if validation == "TARGET_WIRE_GEOMETRY_VERIFIED":
                observed.append((instance, slot, wires[0]))
        if len(observed) < MIN_PEERS:
            continue
        family_id = hashlib.sha256(repr(family[0]).encode()).hexdigest()[:20]
        for instance, slot in subjects:
            peers = []
            positions = {tuple(round(axis, 2) for axis in slot.point)}
            for peer_instance, peer_slot, peer_wire in observed:
                point = tuple(round(axis, 2) for axis in peer_slot.point)
                # Copied sheets at the same drawing coordinates cannot vote twice.
                if _owner(peer_instance) == _owner(instance) or point in positions:
                    continue
                positions.add(point)
                covered_by = _ports_on_slot(peer_slot.point, known[_instance_root(peer_instance)])
                peers.append({"instance_path": peer_instance.nested_path, "definition": peer_instance.definition_name,
                              "body_primitive": _primitive_ref(peer_slot.lead.primitive), "wire_contact": peer_wire,
                              "existing_port_ids": sorted({port["port_id"] for port in covered_by if port.get("port_id")})})
                if len(peers) == MIN_PEERS:
                    break
            if len(peers) == MIN_PEERS:
                candidates.append((instance, slot, {"structure_id": family_id}, peers))

    results = []
    for instance, slot, source, peers in candidates:
        # A missing port means no existing physical marker on this owner and slot.
        if next(_ports_on_slot(slot.point, known[_instance_root(instance)]), None) is not None:
            continue
        status, wires, competing = verify(instance, slot)
        geometry_id = hashlib.sha256(repr(slot.key).encode()).hexdigest()[:16]
        results.append({
            "project_id": project_id, "file_id": instance.file_id, "sheet_id": instance.sheet_id,
            "instance_path": instance.nested_path, "insert_handle": instance.entity_handle,
            "definition": instance.definition_name,
            "marker_handle": f"discovered:{geometry_id}", "coordinates": [list(slot.point)],
            "wire_contacts": wires, "coverage_status": "candidate",
            "electrical_union_eligible": False,
            "sources": ["project_symbol_discovery"],
            "reason_codes": ["PROJECT_REPEATED_PORT_SLOT" if peers else "APPROVED_SYMBOL_PORT", status],
            "evidence": {"body_primitive": _primitive_ref(slot.lead.primitive), "source": source,
                         "slot_local": [list(point) for point in slot.key], "body_size": list(slot.body_size),
                         "body_segment_count": slot.body_segment_count,
                         "peer_observations": peers, "competing_primitives": competing},
        })
    return sorted(results, key=lambda row: (row["file_id"], row["sheet_id"], row["instance_path"], row["marker_handle"]))
