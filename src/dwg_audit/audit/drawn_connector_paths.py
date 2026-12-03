"""Recognize physical wires between numbered connector rows drawn as CAD entities."""
from __future__ import annotations

import hashlib
import json
import math
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass

from dwg_audit.audit.drawn_connector_identity import connector_rectangles, connector_witness_index, contains_points
from dwg_audit.domain.models import LineGroup, Pair, TextItem, is_dxf_invisible_text, is_invisible_text


_TITLE = re.compile(r"([A-Z]{1,5}\d{1,4})(?:\s*[:：]\s*\S.*)?", re.IGNORECASE)
_PIN = re.compile(r"[1-9]\d{0,2}")
_SWITCH_DESIGNATOR = re.compile(r"K[1-9]\d{0,3}", re.IGNORECASE)
_NON_WIRE_LAYERS = {"BORDER", "DIM", "DEFPOINTS"}


@dataclass(frozen=True, slots=True)
class _Circle:
    handle: str
    center: tuple[float, float]
    radius: float


@dataclass(frozen=True, slots=True)
class _Pin:
    circle: _Circle
    number: int
    text: TextItem


@dataclass(frozen=True, slots=True)
class _SwitchContact:
    text: TextItem
    geometry: dict
    role: str
    attached_blade: tuple | None = None


def _within_x(items, coordinates, lower, upper):
    return items[bisect_left(coordinates, lower):bisect_right(coordinates, upper)]


def _difference(a, b):
    return a[0] - b[0], a[1] - b[1]


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1]


def _cross(a, b):
    return a[0] * b[1] - a[1] * b[0]


def _point_segment_distance(point, start, end):
    vector = _difference(end, start)
    offset = _difference(point, start)
    fraction = max(0.0, min(1.0, _dot(offset, vector) / _dot(vector, vector)))
    return math.hypot(offset[0] - fraction * vector[0], offset[1] - fraction * vector[1])


def _corners(text):
    geometry = json.loads(text.text_geometry_json or "{}")
    if geometry.get("corners"):
        return geometry["corners"]
    return [(text.bbox_min_x, text.bbox_min_y), (text.bbox_min_x, text.bbox_max_y),
            (text.bbox_max_x, text.bbox_min_y), (text.bbox_max_x, text.bbox_max_y)]


def _center(corners):
    return tuple(sum(point[axis] for point in corners) / len(corners) for axis in (0, 1))


def _numbered_pins(circles, texts):
    labels = []
    for text in texts:
        if _PIN.fullmatch(text.normalized_text):
            corners = _corners(text)
            center = _center(corners)
            labels.append((center[0], text, center, corners))
    labels.sort(key=lambda item: item[0])
    coordinates = [item[0] for item in labels]
    by_number = defaultdict(list)
    for circle in circles:
        x, _ = circle.center
        tolerance = circle.radius * 0.3
        matching = [text for _, text, center, corners in _within_x(labels, coordinates, x-tolerance, x+tolerance)
                    if math.dist(center, circle.center) <= tolerance
                    and all(math.dist(point, circle.center) <= 1.25 * circle.radius for point in corners)]
        if len(matching) == 1:
            pin = _Pin(circle, int(matching[0].normalized_text), matching[0])
            by_number[pin.number].append(pin)
    return by_number


def _name_row(row, titles, direction):
    base = row[0].circle.center
    radius = row[0].circle.radius
    span = math.dist(base, row[-1].circle.center)
    matches = []
    for text, name, corners in titles:
        text_offset = _difference(_center(corners), base)
        along, across = _dot(text_offset, direction), abs(_cross(text_offset, direction))
        projected = [_dot(_difference(point, base), direction) for point in corners]
        # A short designator beside pin 1, or a caption over multiple pins of its row.
        label = across <= 1.3 * radius and -4 * radius <= max(projected) <= -radius
        caption = (":" in text.normalized_text or "：" in text.normalized_text)
        caption = (caption and 1.5 * radius <= across <= 4.5 * radius and 0 <= along <= span + radius
                   and sum(min(projected) <= math.dist(base, pin.circle.center) <= max(projected)
                           for pin in row) >= 2)
        if label or caption:
            matches.append((name, text))
    return matches[0] if len(matches) == 1 else None


def _connector_rows(circles, texts):
    pins = _numbered_pins(circles, texts)
    titles = [(text, match[1].upper(), _corners(text)) for text in texts
              if (match := _TITLE.fullmatch(text.normalized_text))]
    rows = []
    for first in pins[1]:
        base = first.circle.center
        radius = first.circle.radius
        tolerance = radius * 0.04
        for second in pins[2]:
            step = _difference(second.circle.center, base)
            pitch = math.hypot(*step)
            if not 2.05 * radius <= pitch <= 6 * radius or abs(second.circle.radius-radius) > tolerance:
                continue
            row = [first, second]
            for number in range(3, max(pins) + 1):
                target = base[0] + (number-1)*step[0], base[1] + (number-1)*step[1]
                matching = [pin for pin in pins[number]
                            if math.dist(pin.circle.center, target) <= tolerance
                            and abs(pin.circle.radius-radius) <= tolerance]
                if not matching:
                    break
                if len(matching) != 1:
                    row = []
                    break
                row.extend(matching)
            if len(row) < 4:
                continue
            title = _name_row(row, titles, (step[0]/pitch, step[1]/pitch))
            if title:
                rows.append((title, row))
    title_counts = Counter(title[1].text_id for title, _ in rows)
    pin_counts = Counter(pin.circle.handle for _, row in rows for pin in row)
    return [(title, row) for title, row in rows
            if title_counts[title[1].text_id] == 1 and all(pin_counts[pin.circle.handle] == 1 for pin in row)]


def _line_ends(line):
    return (line.start_x, line.start_y), (line.end_x, line.end_y)


def _row_axis(row):
    dx, dy = _difference(row[-1].circle.center, row[0].circle.center)
    length = math.hypot(dx, dy)
    return dx / length, dy / length


def _row_ownership(title, row, labels, witnesses, scope):
    axis = _row_axis(row)
    anchors = []
    owners = set()
    for pin in row:
        center, radius = pin.circle.center, pin.circle.radius
        matches = []
        for text, corners in labels:
            offsets = [_difference(point, center) for point in corners]
            along = [_dot(offset, axis) for offset in offsets]
            across = [_cross(offset, axis) for offset in offsets]
            if not min(along) <= 0 <= max(along) or max(along) - min(along) >= 1.7 * radius:
                continue
            near = min(across) if min(across) > 0 else -max(across)
            if 1.05 * radius <= near <= 2 * radius and max(across) - min(across) > 1.8 * radius:
                matches.append(text)
        if len(matches) > 1:
            return None
        if not matches:
            continue
        text = matches[0]
        candidates = witnesses.get((title, pin.number, text.normalized_text), ())
        claims = [item for item in candidates if item["file_id"] != scope[0] and item["sheet_id"] != scope[1]]
        schematic = [item for item in claims if item["view"] == "schematic"]
        strip = [item for item in claims if item["view"] == "terminal_strip"]
        if not schematic or not strip:
            continue
        devices = {item["device"] for item in claims}
        if len(devices) != 1:
            return None
        support = [item for item in schematic if any(
            item["file_id"] != other["file_id"] and item["sheet_id"] != other["sheet_id"] for other in strip
        )]
        if not support:
            continue
        owners.update((item["device"], item["file_id"], item["sheet_id"], *item["owner"]) for item in support)
        anchors.append({"pin_number": pin.number, "pin_circle_handle": pin.circle.handle,
                        "pin_text_handle": pin.text.handle, "strip_terminal": text.normalized_text,
                        "strip_text_handle": text.handle, "witnesses": [*support, *strip]})
    return (next(iter(owners)), anchors) if len(anchors) >= 2 and len(owners) == 1 else None


def _connector_ownership(rows, texts, primitives, witnesses, scope):
    frames, panels = connector_rectangles(primitives)
    registered = defaultdict(list)
    known_strips = {key[2] for key in witnesses}
    for panel in panels:
        x0, y0, x1, y1 = panel["bbox"]
        page_frames = [frame for frame in frames if contains_points(frame, ((x0, y0), (x1, y1)))]
        frame_owners = {item["owner_handle"] for item in page_frames}
        if len(frame_owners) != 1:
            continue
        # A frame can have nested inner and outer rims. Use the smallest one
        # containing the entire device view.
        frame = min(page_frames, key=lambda item: (item["bbox"][2] - item["bbox"][0])
                    * (item["bbox"][3] - item["bbox"][1]))
        included = [(title, row) for title, row in rows if contains_points(panel, [
            *_corners(title[1]), *(pin.circle.center for pin in row),
        ])]
        if len(included) < 2 or len({title[0] for title, _ in included}) != len(included):
            continue
        labels = []
        for text in texts:
            if text.normalized_text in known_strips:
                corners = _corners(text)
                if contains_points(panel, corners):
                    labels.append((text, corners))
        for (name, title), row in included:
            binding = _row_ownership(name, row, labels, witnesses, scope)
            if binding:
                owner, anchors = binding
                registered[title.handle].append((owner, panel, frame, anchors))
    return {handle: values[0] for handle, values in registered.items() if len(values) == 1}


def _contact_side(row, pin, point):
    offset = _difference(point, pin.circle.center)
    alignment = _dot(offset, _row_axis(row)) / pin.circle.radius
    if alignment > 0.99 and pin is row[-1]:
        return "row_end"
    if alignment < -0.99 and pin is row[0]:
        return "row_start"
    return "row_side"


def _radial_contact(point, other, circle, tolerance):
    if abs(math.dist(point, circle.center) - circle.radius) > tolerance:
        return False
    outward = _difference(point, circle.center)
    along_line = _difference(other, point)
    return _dot(outward, along_line) >= 0.99 * circle.radius * math.hypot(*along_line)


def _contained_duplicate(start, inner, outer, tolerance):
    short = _difference(inner, start)
    long = _difference(outer, start)
    length = math.hypot(*long)
    return (_dot(short, long) > 0 and math.hypot(*short) + tolerance < length
            and abs(_cross(short, long)) <= tolerance * length)


def _open_switch_contacts(texts, tolerance, lines, points, nearby, attached, allowed):
    """An angled blade with a free tip faces a separate collinear fixed lead."""
    candidates = []
    for text in texts:
        if not _SWITCH_DESIGNATOR.fullmatch(text.normalized_text):
            continue
        scale = text.raw_height or text.height
        center = _center(_corners(text))
        x, y = center
        angle = math.radians(text.rotation_deg)
        writing = math.cos(angle), math.sin(angle)
        for moving in nearby((x-5*scale, y), (x+5*scale, y)):
            if moving[0] not in allowed:
                continue
            hinge = points[moving]
            outer = points[moving[0], 1-moving[1]]
            length = lines[moving[0]].length
            axis = tuple(value / length for value in _difference(hinge, outer))
            if (not 0.6*scale <= length <= 6*scale or abs(_dot(writing, axis)) < 0.96
                    or not tolerance < _dot(_difference(center, outer), axis) < length-tolerance
                    or abs(_cross(_difference(center, outer), axis)) > 1.3*scale):
                continue
            joint = attached(moving)
            if len(joint) != 1 or joint[0][0] not in allowed:
                continue
            blade = joint[0]
            tip = blade[0], 1-blade[1]
            tip_offset = _difference(points[tip], hinge)
            height, gap = _dot(tip_offset, axis), abs(_cross(tip_offset, axis))
            if (not 0.8*scale <= height <= 3*scale or not 0.18*height <= gap <= 0.75*height
                    or attached(tip)):
                continue
            tx, ty = points[tip]
            for fixed in nearby((tx-gap-tolerance, ty), (tx+gap+tolerance, ty)):
                if fixed[0] not in allowed or fixed[0] in {moving[0], blade[0]}:
                    continue
                face = points[fixed]
                face_offset = _difference(face, hinge)
                if (abs(_cross(face_offset, axis)) > tolerance
                        or abs(_dot(face_offset, axis)-height) > tolerance or attached(fixed)):
                    continue
                lead = _difference(points[fixed[0], 1-fixed[1]], face)
                if _dot(lead, axis) <= 0.6*scale or abs(_cross(lead, axis)) > tolerance:
                    continue
                candidates.append((text, fixed, moving, blade, tip))
    texts_by_contact = Counter(end[0] for _, fixed, moving, blade, _ in candidates for end in (fixed, moving, blade))
    contacts_by_text = Counter(text.text_id for text, *_ in candidates)
    switches = {}
    for text, fixed, moving, blade, tip in candidates:
        if contacts_by_text[text.text_id] != 1 or any(texts_by_contact[end[0]] != 1 for end in (fixed, moving, blade)):
            continue
        geometry = {"designator": text.normalized_text.upper(), "designator_handle": text.handle,
                    "contact_state": "open", "fixed_lead_handle": lines[fixed[0]].handle,
                    "moving_lead_handle": lines[moving[0]].handle, "blade_handle": lines[blade[0]].handle,
                    "fixed_point": points[fixed], "blade_tip": points[tip], "blade_pivot": points[moving]}
        switches[fixed] = _SwitchContact(text, geometry, "fixed_contact")
        switches[moving] = _SwitchContact(text, geometry, "moving_contact", blade)
    return switches


def _walk(lines, circles, rows, dots, represented, switch_texts=()):
    tolerance = min(pin.circle.radius for _, row in rows for pin in row) * 1e-4
    by_id = {line.line_id: line for line in lines if line.length > tolerance}
    points = {(line_id, side): point for line_id, line in by_id.items()
              for side, point in enumerate(_line_ends(line))}
    x_sorted = sorted(points, key=lambda end: points[end][0])
    x_values = [points[end][0] for end in x_sorted]

    def nearby(a, b):
        return _within_x(x_sorted, x_values, min(a[0], b[0])-tolerance, max(a[0], b[0])+tolerance)

    def attached(end):
        point = points[end]
        return [other for other in nearby(point, point)
                if other[0] != end[0] and math.dist(points[other], point) <= tolerance]

    contacts = defaultdict(list)
    allowed = {line_id for line_id, line in by_id.items() if line.source_entity_type == "LINE"
               and line.dxf_visible is True and line.layer.upper() not in _NON_WIRE_LAYERS}
    switches = _open_switch_contacts(switch_texts, tolerance, by_id, points, nearby, attached, allowed)
    fixed_lead_outer = {(line_id, 1-side) for (line_id, side), contact in switches.items()
                        if contact.role == "fixed_contact"}
    for title, row in rows:
        for pin in row:
            circle = pin.circle
            x, y = circle.center
            for end in nearby((x-circle.radius, y), (x+circle.radius, y)):
                if end[0] in allowed and _radial_contact(points[end], points[end[0], 1-end[1]], circle, tolerance):
                    contacts[end].append((title, pin))

    duplicates = {}
    for end, matches in contacts.items():
        if len(matches) != 1:
            continue
        adjoining = attached(end)
        shorts = [other for other in adjoining if other in contacts and contacts[other] == matches
                  and _contained_duplicate(points[end], points[other[0], 1-other[1]],
                                           points[end[0], 1-end[1]], tolerance)
                  and not attached((other[0], 1-other[1]))]
        if adjoining and len(adjoining) == len(shorts):
            duplicates[end] = {other[0] for other in shorts}
    duplicate_ids = {line_id for ids in duplicates.values() for line_id in ids}

    def neighbor_ends(end):
        return [other for other in attached(end) if other[0] not in duplicate_ids]

    def materialize(steps):
        return [(by_id[a[0]], points[a], points[b],
                 sorted((by_id[item] for item in duplicates.get(a, set()) | duplicates.get(b, set())),
                        key=lambda line: line.handle)) for a, b in steps]

    def intersects_foreign_geometry(steps, switch=None):
        used = {start[0] for start, _ in steps}
        ignored = duplicates.get(steps[0][0], set()) | duplicates.get(steps[-1][1], set())

        def interior(point, a, b):
            return (min(math.dist(point, a), math.dist(point, b)) > tolerance
                    and _point_segment_distance(point, a, b) <= tolerance)

        def fixed_bank_tap(other, a, b):
            # A sibling's fixed lead can end on the continuous bus. The walk
            # stays on this conductor and does not turn onto an interior tap.
            if not switch or switch.role != "fixed_contact" or other not in fixed_lead_outer:
                return False
            branch = _difference(points[other[0], 1-other[1]], points[other])
            segment = _difference(a, b)
            return abs(_dot(branch, segment)) <= 0.01 * math.hypot(*branch) * math.hypot(*segment)

        junctions = {points[end] for step in steps for end in step}
        for start, end in steps:
            a, b = points[start], points[end]
            if (any(_point_segment_distance(circle.center, a, b) < circle.radius-tolerance for circle in circles)
                    or any(interior(points[other], a, b) for other in nearby(a, b)
                           if other[0] != start[0] and other[0] not in ignored and not fixed_bank_tap(other, a, b))
                    or any(interior((dot.x, dot.y), a, b) for dot in dots)):
                return True
        return any(interior(point, *_line_ends(by_id[line_id])) for line_id in by_id.keys() - used - ignored
                   for point in junctions)

    for start, matches in contacts.items():
        if len(matches) != 1 or start[0] in duplicate_ids or neighbor_ends(start):
            continue
        left = matches[0]
        steps = []
        seen = set()
        entrance = start
        while entrance[0] not in seen:
            line_id, side = entrance
            seen.add(line_id)
            exit_end = line_id, 1-side
            steps.append((entrance, exit_end))
            onward = neighbor_ends(exit_end)
            if exit_end in contacts:
                candidates = contacts[exit_end]
                if (len(candidates) == 1 and not onward and len(steps) >= 3
                        and left[0][0] < candidates[0][0][0]
                        and any(by_id[item].layer.upper() not in {"0", "CONNECT"} and item not in represented
                                for item in seen)
                        and not intersects_foreign_geometry(steps)):
                    yield left, candidates[0], materialize(steps)
                break
            if exit_end in switches:
                switch = switches[exit_end]
                expected = [switch.attached_blade] if switch.attached_blade else []
                if onward == expected and not intersects_foreign_geometry(steps, switch):
                    taps = sorted(by_id[other[0]].handle for other in fixed_lead_outer
                                  if other[0] not in seen and any(
                                      _point_segment_distance(points[other], points[a], points[b]) <= tolerance
                                      for a, b in steps)) if switch.role == "fixed_contact" else []
                    yield left, _SwitchContact(switch.text, {**switch.geometry, "fixed_bank_tap_handles": taps},
                                               switch.role, switch.attached_blade), materialize(steps)
                break
            if len(onward) != 1 or onward[0][0] not in allowed or onward[0] in contacts:
                break
            if neighbor_ends(onward[0]) != [exit_end]:
                break
            entrance = onward[0]


def _connector_contact(endpoint, row, point, scope):
    (name, title), pin = endpoint
    return {"connector": name, "title_handle": title.handle,
            "pin_number": pin.number, "pin_text_handle": pin.text.handle, "circle_handle": pin.circle.handle,
            "circle_center": pin.circle.center, "circle_radius": pin.circle.radius,
            "contact_side": _contact_side(row, pin, point),
            "physical_key": [*scope, title.handle, pin.circle.handle]}


def _emit_switch_path(scope, left, switch, row, steps, rectangles, line_groups, pairs):
    (name, title), pin = left
    text, geometry = switch.text, switch.geometry
    frames, panels = rectangles
    anchors = [*_corners(title), *(item.circle.center for item in row), *_corners(text),
               geometry["fixed_point"], geometry["blade_tip"], geometry["blade_pivot"],
               *(point for _, a, b, _ in steps for point in (a, b))]
    matches = [panel for panel in panels if contains_points(panel, anchors)]
    if len(matches) != 1:
        return
    [panel] = matches
    x0, y0, x1, y1 = panel["bbox"]
    page_frames = [frame for frame in frames if contains_points(frame, ((x0, y0), (x1, y1)))]
    frame_owners = {frame["owner_handle"] for frame in page_frames}
    key, group, segments = _record_path(scope, "switch", steps, line_groups)
    file_id, sheet_id = scope
    left_value = f"{name}-{pin.number}"
    lead = steps[-1][0].handle
    local_key = [file_id, sheet_id, text.handle, lead]
    end_contact = {**geometry, "role": switch.role, "lead_handle": lead, "pin_number": None,
                   "physical_key": local_key}
    evidence = {"source": "drawn_switch_contact_path", "ordinary_pair_eligible": False,
                "global_identity_eligible": False, "electrical_union_eligible": False,
                "local_relation_state": "RESOLVED", "device_frame": panel,
                "sheet_frame_owner_handle": next(iter(frame_owners)) if len(frame_owners) == 1 else None,
                "switch_pin_number_state": "INCOMPLETE", "switch_pin_number_reason": "switch_pin_number_unverified",
                "wire_path": {"segments": segments, "start_contact": _connector_contact(left, row, steps[0][1], scope),
                              "end_contact": end_contact}}
    pairs.append(Pair(f"PDS{key}", group.line_group_id, sheet_id, file_id, None, left_value, None, 1.0, "review",
        "Visible wire to an open switch contact with no verified pin number.", confidence_bucket="review",
        evidence=evidence, left_text_id=pin.text.text_id, right_text_id=text.text_id,
        left_coord_x=group.start_x, left_coord_y=group.start_y, right_coord_x=group.end_x, right_coord_y=group.end_y,
        pair_key=f"{left_value}->", pair_kind="wire_component_mapping"))


def _record_path(scope, kind, steps, line_groups):
    file_id, sheet_id = scope
    handles = ",".join(line.handle for line, _, _, _ in steps)
    key = hashlib.sha256(f"{file_id}:{sheet_id}:{kind}:{handles}".encode()).hexdigest()[:16]
    prefix = "GDS" if kind == "switch" else "GDC"
    start, end = steps[0][1], steps[-1][2]
    members = [member for line, _, _, duplicates in steps for member in (line, *duplicates)]
    group = LineGroup(f"{prefix}{key}", sheet_id, file_id, *start, *end,
        sum(line.length for line, _, _, _ in steps), 1.0, [line.line_id for line in members],
        sorted({line.layer for line in members}), "polyline")
    line_groups.append(group)
    segments = [{"line_id": line.line_id, "handle": line.handle, "layer": line.layer,
                 "start": a, "end": b, "duplicate_handles": [item.handle for item in duplicates]}
                for line, a, b, duplicates in steps]
    return key, group, segments


def extract_drawn_connector_paths(pages, texts, lines, primitives, dots, line_groups, pairs):
    """Append proved connector paths to the normal pair and line-group streams."""
    component_scopes = {(page.file_id, page.sheet_id) for page in pages
                        if page.route_target == "ComponentDiagramExtractor"}
    represented = {line_id for group in line_groups for line_id in group.member_line_ids}
    switch_scopes = {(text.file_id, text.sheet_id) for text in texts if _SWITCH_DESIGNATOR.fullmatch(text.normalized_text)
                     and not text.source_block_name and not is_invisible_text(text) and not is_dxf_invisible_text(text)}
    scopes = ({(line.file_id, line.sheet_id) for line in lines if line.dxf_visible is True
              and line.source_entity_type == "LINE" and not line.source_block_name
              and line.layer.upper() not in {"0", "CONNECT", *_NON_WIRE_LAYERS}
              and line.line_id not in represented} | switch_scopes) & component_scopes
    texts_by_scope, lines_by_scope, circles_by_scope, dots_by_scope = (defaultdict(list) for _ in range(4))
    primitives_by_scope = defaultdict(list)
    for text in texts:
        scope = text.file_id, text.sheet_id
        if (scope in scopes and not text.source_block_name
                and not is_invisible_text(text) and not is_dxf_invisible_text(text)):
            texts_by_scope[scope].append(text)
    for line in lines:
        scope = line.file_id, line.sheet_id
        if scope in scopes and not line.source_block_name and line.dxf_visible is not False:
            lines_by_scope[scope].append(line)
    for item in primitives:
        scope = item.file_id, item.sheet_id
        if scope in scopes and item.layout_name == "Model" and item.visible:
            primitives_by_scope[scope].append(item)
        if (scope in scopes and item.layout_name == "Model" and item.visible
                and item.primitive_kind == "CIRCLE" and not item.parent_handle
                and item.layer.upper() not in _NON_WIRE_LAYERS):
            geometry = json.loads(item.world_geometry_json)
            if geometry.get("radius", 0) > 0 and len(geometry.get("center", [])) >= 2:
                circles_by_scope[scope].append(_Circle(item.entity_handle, tuple(geometry["center"][:2]), geometry["radius"]))
    for dot in dots:
        dots_by_scope[dot.file_id, dot.sheet_id].append(dot)
    claimed = {(pair.file_id, pair.sheet_id, frozenset((pair.left_text_id, pair.right_text_id)))
               for pair in pairs if pair.status == "pass"}
    witnesses = None
    for (file_id, sheet_id), circles in circles_by_scope.items():
        scope = file_id, sheet_id
        rows = _connector_rows(circles, texts_by_scope[scope])
        if not rows or (len(rows) < 2 and scope not in switch_scopes):
            continue
        ownership = None
        rectangles = connector_rectangles(primitives_by_scope[scope]) if scope in switch_scopes else ([], [])
        switch_texts = texts_by_scope[scope] if rectangles[1] else ()
        by_title = {title[1].handle: row for title, row in rows}
        for left, right, steps in _walk(lines_by_scope[scope], circles, rows, dots_by_scope[scope], represented, switch_texts):
            if isinstance(right, _SwitchContact):
                _emit_switch_path(scope, left, right, by_title[left[0][1].handle], steps, rectangles, line_groups, pairs)
                continue
            values = [f"{title[0]}-{pin.number}" for title, pin in (left, right)]
            claim = file_id, sheet_id, frozenset((left[1].text.text_id, right[1].text.text_id))
            if claim in claimed:
                continue
            claimed.add(claim)
            start, end = steps[0][1], steps[-1][2]
            key, group, segments = _record_path(scope, "connector", steps, line_groups)
            endpoint_evidence = [_connector_contact(endpoint, by_title[endpoint[0][1].handle], point, scope)
                                 for endpoint, point in ((left, start), (right, end))]
            evidence = {"source": "drawn_connector_path", "ordinary_pair_eligible": False,
                        "global_identity_eligible": False, "wire_path": {"segments": segments,
                        "start_contact": endpoint_evidence[0], "end_contact": endpoint_evidence[1]}}
            if ownership is None:
                if witnesses is None:
                    witnesses = connector_witness_index(pairs, texts)
                ownership = _connector_ownership(rows, texts_by_scope[scope], primitives_by_scope[scope],
                                                 witnesses, scope) if witnesses else {}
            owners = [ownership.get(contact["title_handle"]) for contact in endpoint_evidence]
            if all(owners) and owners[0][:3] == owners[1][:3]:
                (device, *owner), panel, frame, _ = owners[0]
                contained = contains_points(panel, [point for _, a, b, _ in steps for point in (a, b)])
                unambiguous = all(registered[1] == panel for registered in ownership.values() if registered[0][0] == device)
                if contained and unambiguous:
                    evidence["global_identity_eligible"] = True
                    evidence["connector_identity"] = {
                        "authority": "corroborated_connector_rows", "device": device, "device_owner": owner,
                        "device_frame": panel, "sheet_frame": frame,
                        **{side: {"canonical": device + value, "physical_key": contact["physical_key"],
                                  "anchors": registration[3]} for side, value, contact, registration in
                           zip(("left", "right"), values, endpoint_evidence, owners, strict=True)},
                    }
            pairs.append(Pair(f"PDC{key}", group.line_group_id, sheet_id, file_id, None, *values, 1.0, "pass",
                "Visible wire between numbered connector pin circles.", confidence_bucket="high",
                evidence=evidence,
                left_text_id=left[1].text.text_id, right_text_id=right[1].text.text_id,
                left_coord_x=start[0], left_coord_y=start[1], right_coord_x=end[0], right_coord_y=end[1],
                pair_key=f"{values[0]}->{values[1]}", pair_kind="wire_component_mapping"))
