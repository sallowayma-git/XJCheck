"""Resolve drawn connector ownership using corroborated external pin labels."""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict

from dwg_audit.domain.models import is_dxf_invisible_text, is_invisible_text


_ADDRESS = re.compile(r"([A-Z0-9]+(?:-[A-Z0-9]+)*n)([A-Z]{1,5}\d{1,4})-([1-9]\d{0,2})", re.I)
_STRIP_TERMINAL = re.compile(r"[A-Z]{1,5}[1-9]\d{0,3}")
_FRAME_NAME = re.compile(r"SignBlock(?:[_.-].*)?", re.I)


def _native_connector_witness(pair):
    evidence = pair.evidence or {}
    if (pair.status != "pass" or not math.isfinite(pair.confidence) or pair.confidence < 0.95
            or evidence.get("source") != "superworks"
            or evidence.get("native_resolution_state") != "RESOLVED"
            or evidence.get("recognition_state") not in {None, "RESOLVED"}
            or evidence.get("sw_conflicts")
            or evidence.get("terminal_identity_conflicts")):
        return None
    left, right = str(pair.left_value or ""), str(pair.right_value or "")
    sw = evidence.get("superworks") or {}
    table = evidence.get("table_mapping") or {}
    view = (evidence.get("view_scope") or {}).get("view")
    if view == "schematic" and pair.pair_kind == "wire_component_mapping":
        for pin_value, strip_value, pin, terminal in (
            (left, right, sw.get("left") or {}, sw.get("right") or {}),
            (right, left, sw.get("right") or {}, sw.get("left") or {}),
        ):
            if _ADDRESS.fullmatch(pin_value) and _STRIP_TERMINAL.fullmatch(strip_value):
                break
        else:
            return None
        for end, value in ((pin, pin_value), (terminal, strip_value)):
            proof = end.get("validation") or {}
            if (end.get("value") != value or not end.get("label_handle") or not end.get("label_text_id")
                    or end.get("wire_touched") is not True or end.get("reason_codes")
                    or len(end.get("port_ids") or ()) != 1
                    or proof.get("handle_resolved") is not True or proof.get("reciprocal_ok") is not True
                    or proof.get("stale_suspect") is not False):
                return None
        if not pin.get("pin_handle") or pin.get("label_text_id") == pin.get("pin_text_id"):
            return None
        owner = [pin["label_text_id"], pin["label_handle"]]
    elif view == "terminal_strip" and pair.pair_kind == "table_mapping":
        strip_value, pin_value = left, right
        proof = sw.get("validation") or {}
        if (not _ADDRESS.fullmatch(pin_value) or not _STRIP_TERMINAL.fullmatch(strip_value)
                or table.get("mapping_mode") != "terminal_header_table"
                or table.get("logical_endpoint") != strip_value or table.get("right_value") != pin_value
                or table.get("endpoint_column_authority") != "superworks_reciprocal_row_reference"
                or table.get("row_number_sequence_valid") is not True
                or not sw.get("row_handle") or not sw.get("connection_handle")
                or proof.get("handle_resolved") is not True or proof.get("reciprocal_ok") is not True
                or proof.get("header_mismatch") is not False):
            return None
        owner = None
    else:
        return None
    device, connector, number = _ADDRESS.fullmatch(pin_value).groups()
    return connector.upper(), int(number), strip_value, device[:-1].upper() + "n", view, owner


def connector_witness_index(pairs, texts):
    by_text_id = {(text.file_id, text.sheet_id, text.text_id): text for text in texts}
    by_anchor = defaultdict(list)
    for pair in pairs:
        witness = _native_connector_witness(pair)
        if witness is None:
            continue
        connector, number, strip, device, view, owner = witness
        if owner:
            label = by_text_id.get((pair.file_id, pair.sheet_id, owner[0]))
            if (label is None or label.handle != owner[1] or label.normalized_text.casefold() != device.casefold()
                    or is_invisible_text(label) or is_dxf_invisible_text(label)):
                continue
        by_anchor[connector, number, strip].append({
            "pair_id": pair.pair_id, "file_id": pair.file_id, "sheet_id": pair.sheet_id,
            "device": device, "view": view, "owner": owner,
        })
    return by_anchor


def connector_rectangles(primitives):
    """Return closed CAD polylines and distinguish their actual frame INSERT."""
    by_entity = defaultdict(list)
    frame_owners = set()
    for item in primitives:
        if item.layout_name != "Model" or not item.visible:
            continue
        if (item.primitive_kind == "INSERT" and not item.parent_handle
                and _FRAME_NAME.fullmatch(item.definition_name or "")):
            frame_owners.add(item.entity_handle)
        if item.primitive_kind == "LINE" and item.source_entity_type in {"LWPOLYLINE", "POLYLINE"}:
            by_entity[item.parent_handle, item.entity_handle].append(item)
    frames, panels = [], []
    for (parent, handle), edges in by_entity.items():
        if len(edges) != 4 or (parent and parent not in frame_owners):
            continue
        sides = set()
        for edge in edges:
            geometry = json.loads(edge.world_geometry_json)
            sides.add(frozenset(tuple(round(v, 6) for v in geometry[name][:2]) for name in ("start", "end")))
        points = {point for side in sides for point in side}
        xs, ys = {x for x, _ in points}, {y for _, y in points}
        if (len(sides) != 4 or len(points) != 4 or len(xs) != 2 or len(ys) != 2
                or any(len({x for x, _ in side}) == len({y for _, y in side}) for side in sides)):
            continue
        box = {"handle": handle, "owner_handle": parent, "bbox": [min(xs), min(ys), max(xs), max(ys)]}
        (frames if parent else panels).append(box)
    return frames, panels


def contains_points(box, points):
    min_x, min_y, max_x, max_y = box["bbox"]
    return all(min_x < x < max_x and min_y < y < max_y for x, y in points)


def drawn_connector_endpoint(pair, side):
    evidence = pair.evidence or {}
    if (evidence.get("source") != "drawn_connector_path" or pair.status != "pass"
            or evidence.get("global_identity_eligible") is not True):
        return None
    binding = evidence.get("connector_identity") or {}
    local = (evidence.get("wire_path") or {}).get("start_contact" if side == "left" else "end_contact") or {}
    claim = binding.get(side) or {}
    device = binding.get("device")
    connector, number = local.get("connector"), local.get("pin_number")
    alias = getattr(pair, f"{side}_value")
    if (binding.get("authority") != "corroborated_connector_rows"
            or not device or not connector or type(number) is not int or alias != f"{connector}-{number}"
            or claim.get("canonical") != f"{device}{alias}"
            or claim.get("physical_key") != local.get("physical_key")
            or local.get("physical_key") != [pair.file_id, pair.sheet_id, local.get("title_handle"), local.get("circle_handle")]
            or not local.get("title_handle") or not local.get("circle_handle")
            or not (binding.get("device_frame") or {}).get("handle")
            or not (binding.get("sheet_frame") or {}).get("owner_handle")
            or len(claim.get("anchors") or ()) < 2):
        return None
    return claim["canonical"]


def comparable_drawn_connector_pairs(pairs):
    """Check retained owner witnesses against the same production pair stream on rerun."""
    natives = {}
    candidates = []
    for pair in pairs:
        if (pair.evidence or {}).get("source") == "drawn_connector_path":
            if all(drawn_connector_endpoint(pair, side) for side in ("left", "right")):
                candidates.append(pair)
        elif (pair.evidence or {}).get("source") == "superworks":
            witness = _native_connector_witness(pair)
            if witness:
                natives[pair.pair_id] = pair, witness
    for pair in candidates:
        binding = pair.evidence["connector_identity"]
        scope = (pair.file_id, pair.sheet_id)
        owners = set()
        for side in ("left", "right"):
            contact = pair.evidence["wire_path"]["start_contact" if side == "left" else "end_contact"]
            anchors = binding[side]["anchors"]
            supports = set()
            for anchor in anchors:
                sources = set()
                expected = contact["connector"], anchor.get("pin_number"), anchor.get("strip_terminal"), binding["device"]
                for item in anchor.get("witnesses", ()):
                    native, witness = natives.get(item.get("pair_id"), (None, None))
                    source_scope = (item.get("file_id"), item.get("sheet_id"))
                    if (witness == (*expected, item.get("view"), item.get("owner"))
                            and source_scope == (native.file_id, native.sheet_id)
                            and source_scope[0] != scope[0] and source_scope[1] != scope[1]):
                        sources.add((item["view"], *source_scope))
                        if item["view"] == "schematic":
                            owners.add((*source_scope, *item["owner"]))
                if any(a[0] == "schematic" and b[0] == "terminal_strip" and a[1] != b[1] and a[2] != b[2]
                       for a in sources for b in sources):
                    supports.add(expected[1])
            if len(supports) < 2:
                break
        else:
            if len(owners) == 1 and list(next(iter(owners))) == binding.get("device_owner"):
                yield pair
