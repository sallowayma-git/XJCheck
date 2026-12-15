"""Identify the two sides of an open contact without joining them electrically.

A contact role belongs to an INSERT and one of its own physical markers. A
caption, the terminal at the end of a lead, and a row in another drawing are
separate observations. None of them assigns an engineering number to the switch.
"""
from __future__ import annotations

from collections import defaultdict
import json
import math
from pathlib import Path
import re

from dwg_audit.audit.native_pin_binding import EXACT, _inside
from dwg_audit.domain.models import is_invisible_text


def _axes(start, end):
    length = math.dist(start, end)
    ux, uy = ((b - a) / length for a, b in zip(start, end))

    def local(point):
        x, y = point[0] - start[0], point[1] - start[1]
        return x * ux + y * uy, y * ux - x * uy
    return length, local


def _other(ends, point):
    matches = [ends[1 - i] for i in (0, 1) if math.dist(ends[i], point) <= EXACT]
    return matches[0] if len(matches) == 1 else None


def open_contact(pins, segments):
    """Two collinear leads, a blade hinged at one and a free tip facing the other."""
    if len(pins) != 2 or len(segments) != 3 or math.dist(pins[0].point, pins[1].point) <= EXACT:
        return None
    length, local = _axes(pins[0].point, pins[1].point)
    leads = []
    for pin in pins:
        hits = [(key, far) for key, ends in segments.items() if (far := _other(ends, pin.point))]
        if len(hits) != 1 or abs(local(hits[0][1])[1]) > EXACT:
            return None
        leads.append(hits[0])
    if leads[0][0] == leads[1][0]:
        return None
    x, y = [local(face)[0] for _, face in leads]
    if not EXACT < x < y - EXACT < length - 2 * EXACT:
        return None
    blade, = segments.keys() - {leads[0][0], leads[1][0]}
    for side in (0, 1):
        tip = _other(segments[blade], leads[side][1])
        if tip is None:
            continue
        along, gap = local(tip)
        if (abs(along - (x if side else y)) <= EXACT and abs(gap) > EXACT
                and .18 <= abs(gap) / (y - x) <= .75):
            return {pins[side]: "blade_hinge", pins[1 - side]: "fixed_contact"}
    return None


def _symbols(primitives, owners):
    grouped = defaultdict(dict)
    unsupported = set()
    for p in primitives:
        owner = p.file_id, p.sheet_id, p.parent_handle
        if owner not in owners or not p.visible:
            continue
        if (p.nested_path != owners[owner] or p.source_entity_type != "LINE"
                or p.primitive_kind != "LINE" or p.entity_handle in grouped[owner]):
            unsupported.add(owner)
            continue
        try:
            geom = json.loads(p.world_geometry_json)
        except (TypeError, ValueError):
            unsupported.add(owner)
            continue
        pts = geom.get("start"), geom.get("end")
        if not all(v and len(v) == 3 and all(map(math.isfinite, v)) and abs(v[2]) <= EXACT for v in pts):
            unsupported.add(owner)
            continue
        grouped[owner][p.entity_handle] = [tuple(v[:2]) for v in pts]
    return {k: v for k, v in grouped.items() if k not in unsupported}


def _caption(text, vertices, span):
    """A visible description above one lead is a row hint, not a pin label."""
    value = text.normalized_text
    if (text.source_block_name or text.dxf_visible is not True or is_invisible_text(text)
            or not value or not (re.search(r"[\u3400-\u9fff]{2}", value) or re.search(r"[a-zA-Z]{3,}", value))
            or text.entity_type not in ("TEXT", "MTEXT") or not text.height > 0):
        return None
    try:
        geometry = json.loads(text.text_geometry_json or "{}")
    except (ValueError, TypeError):
        return None
    corners = geometry.get("corners") or []
    if (len(corners) != 4 or any(len(c) < 2 or not all(map(math.isfinite, c[:2])) for c in corners)
            or math.dist(corners[0], corners[1]) <= EXACT):
        return None
    center = tuple(sum(c[i] for c in corners) / 4 for i in (0, 1))
    if not _inside(vertices, center):
        return None
    length, local = _axes(*span)
    along, offset = local(center)
    start, end = local(corners[0]), local(corners[1])
    # Text must run parallel to the lead and sit on the printed side of it.
    if (not 0 < along < length or abs(end[1] - start[1]) > .02 * abs(end[0] - start[0])
            or not 0 <= math.copysign(1, end[0] - start[0]) * offset <= 2.55 * text.height):
        return None
    return dict(text=value, handle=text.handle, offset=abs(offset), center=list(center))


def _captions(matches):
    # A conservative filter for competing row text. Even when both hints
    # survive, neither establishes a translation, identity or contact state.
    if not matches or len(matches) > 2:
        return []
    if len(matches) == 2:
        a, b = (m["text"] for m in matches)
        if (bool(re.search(r"[\u3400-\u9fff]", a)) == bool(re.search(r"[\u3400-\u9fff]", b))
                or re.findall(r"\d+", a) != re.findall(r"\d+", b)):
            return []
    return sorted(matches, key=lambda m: (-m["offset"], m["handle"]))


def _other_lead(index, records, contact, device):
    scope = contact.owner[:2]
    hits = [(h["wire_handle"], h["wire_side"]) for h in contact.contacts
            if contact.touches(h["wire_handle"], h["wire_side"])]
    if len(hits) != 1:
        return None, "no_unique_drawn_lead"
    handle, side = hits[0]
    peer, reason = index.peer(contact, handle, side)
    if not peer:
        return None, reason
    if not peer.terminal() or index.device(contact, peer) != device:
        return None, "other_device_unverified"
    endpoint = dict(**peer.location(), identity=peer.terminal(), port_id=peer.registered.record_id,
                    category=peer.registered.category)
    lead = dict(**contact.location(), peer=endpoint, wire_handle=handle, wire_side=side)
    record = records.check(scope, lead)
    if not record or record.get("status") != "verified" or record.get("reference") != "local":
        return None, "other_record_unverified"
    lead["native_route"] = record
    return lead, None


def _eligible(binding):
    route = binding.get("native_route") or {}
    return ((binding.get("device") or {}).get("source") == "reciprocal_frame"
            and route.get("status") == "verified" and route.get("reference") == "local"
            and (binding.get("peer") or {}).get("identity") and not binding.get("component"))


def _row_hints(index, symbols, texts):
    # Count competitors even when the other symbol is already covered or
    # lacks an accepted native route. A lead does not have to be in the queue.
    by_page, hints, claimed = defaultdict(list), defaultdict(list), defaultdict(set)
    for text in texts:
        if text.handle and not text.source_block_name and text.dxf_visible is True:
            by_page[text.file_id, text.sheet_id].append(text)
    for owner, roles in symbols.items():
        for pin in roles:
            for frame in index.frames[owner[:2]]:
                if not _inside(frame["vertices"], pin.point):
                    continue
                for hit in pin.contacts:
                    span = index.line(owner[:2], hit["wire_handle"])
                    if not span or min(math.dist(p, pin.point) for p in span) > EXACT:
                        continue
                    for text in by_page[owner[:2]]:
                        hint = _caption(text, frame["vertices"], span)
                        if hint:
                            claimed[(*owner[:2], text.handle)].add(pin)
                            hints[pin, frame["handle"]].append(hint)
    return {(pin, frame): _captions(matches) for (pin, frame), matches in hints.items()
            if all(len(claimed[(*pin.owner[:2], h["handle"])]) == 1 for h in matches)}


def describe_contacts(candidates, index, records, *, primitives, texts, pairs, pages, data):
    pages_of_interest = {(r["file_id"], r["sheet_id"]) for r in candidates if _eligible(r["pin_binding"])}
    if not pages_of_interest:
        return
    owners = {owner: f'{pins[0].refs["block_name"]}[{owner[2]}]' for owner, pins in index.owners.items()
              if owner[:2] in pages_of_interest and len(pins) == 2 and pins[0].refs.get("block_name")}
    shapes = _symbols(primitives, owners)
    symbols = {o: roles for o, shape in shapes.items() if (roles := open_contact(index.owners[o], shape))}
    hints = _row_hints(index, symbols, texts)
    descriptions = []
    for row in candidates:
        owner = row["file_id"], row["sheet_id"], row["insert_handle"]
        if owner not in symbols or not _eligible(row["pin_binding"]):
            continue
        binding = row["pin_binding"]
        pin = index.local(row)
        pins = index.owners[owner]
        if not pin or not all(index.valid(p) and not p.registered and index.at(owner[:2], p.point) == [p]
                              for p in pins):
            continue
        device = binding.get("device") or {}
        frames = [f for f in index.frames[owner[:2]] if f["handle"] == device.get("frame_handle")]
        if len(frames) != 1:
            continue
        frame = frames[0]
        other, = [p for p in pins if p is not pin]
        other_lead, reason = _other_lead(index, records, other, device)
        role = dict(instance_key=[row["project_id"], *owner[:2], row["instance_path"], pin.marker],
                    role=symbols[owner][pin], state="open", opposite_marker=other.marker, opposite_number=other.number,
                    opposite_point=list(other.point), symbol_lines=sorted(shapes[owner]), electrical_union_eligible=False)
        if other_lead and other_lead["peer"]["insert_handle"] != binding["peer"]["insert_handle"]:
            role["opposite_lead"] = other_lead
        else:
            role["opposite_reason"] = reason or "same_terminal_instance"
        binding["contact_role"] = role
        # Either lead may carry the row's caption. Preserve its physical side
        # when viewing the opposite marker. Two competing spans are ambiguous.
        annotated = [(p, hints[p, frame["handle"]]) for p in pins if hints.get((p, frame["handle"]))]
        if len(annotated) == 1:
            source, role["captions"] = annotated[0]
            role["caption_marker"] = source.marker
        descriptions.append((owner, binding))
    if descriptions:
        _check_views(descriptions, index, pairs, pages, data, primitives)


def _plate_pointers(pairs, pages, routes):
    """PCL can point at an unregistered switch. Require its exact page and local slot."""
    from dwg_audit.audit.native_branches import _native_connection_anchor
    from dwg_audit.extract.superworks_loggen import _parse_cross_label

    sheet_numbers = defaultdict(list)
    for page in pages:
        if page.sheet_no:
            sheet_numbers[str(page.sheet_no).strip().lstrip("0")].append(page)
    anchors = defaultdict(list)
    for pair in pairs:
        if not _native_connection_anchor(pair) or pair.evidence.get("sw_conflicts"):
            continue
        origin = pair.evidence.get("physical_identity_binding") or {}
        sw = pair.evidence["superworks"]
        if (origin.get("source") == "numbered_backplate_row" and origin.get("canonical") == pair.left_value
                and (origin.get("physical_key") or [])[:3] == [pair.file_id, pair.sheet_id, sw["symbol_handle"]]):
            anchors[pair.file_id, pair.sheet_id, sw["symbol_handle"], sw["port_id"],
                    sw["connect_line_handle"], pair.left_value].append(pair)
    for route in routes:
        if route.get("source_kind") != "PCL" or not route.get("source_handle"):
            continue
        ref = _parse_cross_label(route.get("lineno_raw"))
        if not ref or not ref["page_no"]:
            continue
        sheets = sheet_numbers.get(ref["page_no"].lstrip("0"), ())
        ends = json.loads(route["ends_json"])
        if len(sheets) != 1 or sheets[0].file_id == route["file_id"] or len(ends) != 2:
            continue
        page = sheets[0]
        page_name = re.sub(r"^\d+\s*", "", Path(page.filename).stem)
        if ref.get("page_name") and ref["page_name"].strip() not in (page_name, page.sheet_title):
            continue
        here, far = ends
        if (here.get("role") != "LOCAL" or here.get("status") != "resolved"
                or here.get("identity_source") != "sw_port" or len(here.get("port_ids") or ()) != 1
                or here.get("file_id") != route["file_id"] or here.get("terminal_handle") != route["owner_handle"]
                or here.get("port_number") != route["logical_pin"] or far.get("role") != "FAR"
                or far.get("terminal_handle") != ref["handle"] or far.get("port_number") != ref["port_number"]
                or far.get("far_source") != "cross_page"
                or far.get("xpage_page_name") != ref.get("page_name")):
            continue
        if far.get("status") == "resolved":
            if (far.get("file_id") != page.file_id or far.get("identity_source") != "sw_port"
                    or len(far.get("port_ids") or ()) != 1):
                continue
        elif not (far.get("status") == "resolved_by_text" and far.get("detail") == "xpage_target_not_sw"
                  and far.get("identity_source") == "text" and not far.get("file_id") and not far.get("port_ids")
                  and far.get("identity") == far.get("far_text_identity")):
            continue
        matches = anchors.get((route["file_id"], route["sheet_id"], route["owner_handle"],
                               here["port_ids"][0], route["wire_handle"], here["identity"]), ())
        if len(matches) != 1 or far.get("far_text_identity") != matches[0].right_value:
            continue
        yield (page.file_id, page.sheet_id, ref["handle"], ref["port_number"]), matches[0], route, far


def _plate_axis(transform):
    """Use the INSERT's own +X axis for left/right, even when reflected."""
    try:
        step, = json.loads(transform)["chain"]
        x, y, _, origin = step["matrix44"]
        ux, uy = x[:2]
        length = math.hypot(ux, uy)
        if (not all(math.isfinite(v) for row in (x, y, origin) for v in row)
                or length <= 1e-9 or math.hypot(*y[:2]) <= 1e-9
                or max(abs(x[2]), abs(y[2]), abs(origin[2])) > EXACT
                or abs(ux * y[0] + uy * y[1]) > 1e-7 * length * math.hypot(*y[:2])):
            return
        return ux / length, uy / length
    except (ValueError, TypeError, KeyError, IndexError):
        return


def _paired_row(part, names, axis):
    """A row is corroborating layout only. It says nothing about switch continuity."""
    from dwg_audit.audit.terminal_identity import parse_device_port

    if (not part or not axis or len(set(names)) != 2 or not part.label.get("resolved")
            or part.instance_path != "/" + part.insert_handle or not part.validation.get("reciprocal_ok")
            or not part.validation.get("handle_resolved") or part.validation.get("stale_suspect") is not False):
        return None
    if any(not isinstance(p.get(k), (float, int)) or not math.isfinite(p[k])
           for p in part.ports for k in ("start_x", "start_y", "end_x", "end_y")):
        return None
    parsed = [parse_device_port(n) for n in names]
    if not all(parsed) or len({(p["device"], p["plugin"]) for p in parsed}) != 1:
        return None
    ux, uy = axis

    def local(p, side):
        x, y = p[side + "_x"], p[side + "_y"]
        return x * ux + y * uy, y * ux - x * uy

    row = []
    for name in names:
        matches = [p for p in part.ports if p.get("endpoint_identity") == name]
        if len(matches) != 1:
            return None
        p = matches[0]
        valid = p.get("validation") or {}
        tags = (p.get("raw_xdata") or {}).get("LD_SYMB1LIB_TERMPOINT") or []
        start, end = local(p, "start"), local(p, "end")
        if (p.get("insert_handle") != part.insert_handle or p.get("instance_path") != "/" + part.insert_handle
                or valid.get("definition_path") != part.instance_path or abs(start[1] - end[1]) > EXACT
                or abs(start[0] - end[0]) <= EXACT
                or p.get("file_id") != part.file_id or p.get("sheet_id") != part.sheet_id
                or not p.get("marker_handle") or not valid.get("handle_resolved")
                or not valid.get("reciprocal_ok") or valid.get("stale_suspect") is not False
                or [str(v) for k, v in tags if k == 1000] != [p.get("port_number")]
                or (part.label.get("normalized") or "") + p["port_number"] != name):
            return None
        row.append(p)
    def center(p):
        return tuple((a + b) / 2 for a, b in zip(local(p, "start"), local(p, "end")))
    first, second = map(center, row)
    if (row[0]["marker_handle"] == row[1]["marker_handle"] or abs(first[1] - second[1]) > EXACT
            or abs(first[0] - second[0]) <= EXACT):
        return None
    left, right = sorted(row, key=lambda p: center(p)[0])
    if left.get("direction") != "向左" or right.get("direction") != "向右":
        return None
    # Adjacent facing columns only. Another marker inside the row breaks it.
    for other in part.ports:
        if other is left or other is right:
            continue
        x, y = center(other)
        if abs(y - first[1]) <= EXACT and center(left)[0] - EXACT <= x <= center(right)[0] + EXACT:
            return None
    return dict(file_id=part.file_id, sheet_id=part.sheet_id, insert_handle=part.insert_handle,
                terminals=names, marker_handles=[p["marker_handle"] for p in row])


def _check_views(descriptions, index, pairs, pages, data, primitives):
    leads = {}
    anchors = defaultdict(list)
    for owner, binding in descriptions:
        role = binding["contact_role"]
        for end in (binding, role.get("opposite_lead")):
            if end:
                leads[(*owner, end["local_number"])] = end["peer"], binding["device"]
    frames = defaultdict(lambda: defaultdict(set))
    contested = set()
    for target, pair, route, far in _plate_pointers(pairs, pages, data.wire_route_rows):
        board = pair.file_id, pair.sheet_id, route["owner_handle"]
        if target in leads:
            # Unregistered pins are checked against the drawn symbol and local
            # wire above. A text fallback by itself cannot identify a pin.
            if far["status"] != "resolved_by_text":
                contested.add(target)
                continue
            peer, device = leads[target]
            group = (*target[:2], device["frame_handle"], device["label_handle"])
            if pair.left_value != peer["identity"]:
                contested.add(target)
                continue
            anchors[target].append(dict(file_id=pair.file_id, sheet_id=pair.sheet_id, pair_id=pair.pair_id,
                source_handle=route["source_handle"], insert_handle=board[2], terminal=pair.left_value,
                raw_pointer=route["lineno_raw"], target_marker=next(
                    p.marker for p in index.owners[target[:3]] if p.number == target[3])))
        else:
            # Other verified device terminals can anchor this enclosure to a
            # particular plate, without claiming that they identify this pin.
            pins = [p for p in index.owners.get(target[:3], ()) if p.number == target[3]
                    and p.registered and index.valid(p) and p.terminal() == pair.left_value
                    and far.get("port_ids") == [p.registered.record_id] and far.get("identity") == pair.left_value]
            if len(pins) != 1:
                continue
            pin = pins[0]
            boxes = [f for f in index.frames[target[:2]] if _inside(f["vertices"], pin.point)]
            if len(boxes) != 1 or boxes[0]["label_handle"] != pin.refs["label"]["handle"]:
                continue
            group = (*target[:2], boxes[0]["handle"], boxes[0]["label_handle"])
        frames[group][board].add(pair.left_value)
    parts = defaultdict(list)
    for part in data.part_instances:
        parts[part.file_id, part.sheet_id, part.insert_handle].append(part)
    transforms = defaultdict(set)
    for p in primitives:
        board = p.file_id, p.sheet_id, p.parent_handle
        if board in parts and p.visible and len(parts[board]) == 1:
            part = parts[board][0]
            if p.nested_path == f"{part.block_name}[{part.insert_handle}]":
                transforms[board].add(p.transform_json)
    for owner, binding in descriptions:
        role, device = binding["contact_role"], binding["device"]
        other = role.get("opposite_lead")
        local_key = (*owner, binding["local_number"])
        other_key = (*owner, role["opposite_number"])
        if any(key in contested or len(anchors[key]) > 1 for key in (local_key, other_key)):
            role["reference_conflict"] = True
            continue
        for key, name in ((local_key, "direct_reference"), (other_key, "opposite_reference")):
            if len(anchors[key]) == 1:
                role[name] = anchors[key][0]
        choices = frames[(*owner[:2], device["frame_handle"], device["label_handle"])]
        if not other or len(choices) != 1:
            continue
        board, = choices
        if len(choices[board]) < 2 or len(parts[board]) != 1 or len(transforms[board]) != 1:
            continue
        layout = _paired_row(parts[board][0], [binding["peer"]["identity"], other["peer"]["identity"]],
                             _plate_axis(next(iter(transforms[board]))))
        if layout:
            role["plate_row"] = dict(layout, distinct_references=len(choices[board]))
