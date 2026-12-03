"""Verify native pin proposals against visible marks in the same INSERT."""
import math
import re
from collections import defaultdict

from dwg_audit.audit.backplate_geometry import panel_for_header, panel_rectangles, text_in_panel
from dwg_audit.audit.terminal_identity import parse_device_port, virtual_owner
from dwg_audit.domain.models import is_dxf_visible_text, is_invisible_text


def _printed_slot_choices(raw):
    if re.fullmatch(r"(?:[1-9]\d?|[A-Z])", raw):
        return [raw]
    match = re.fullmatch(r"([1-9]\d?)\s*-\s*([1-9]\d?)", raw)
    if match and int(match[2]) == int(match[1]) + 1:
        return list(match.groups())
    return []


def _physical_leader(pair, evidence, context):
    sw = evidence["superworks"]
    marker = sw.get("physical_marker") or {}
    scope = pair.file_id, pair.sheet_id
    line = context.line_facts.get((*scope, sw.get("connect_line_id")))
    dest = context.text_facts.get((*scope, pair.right_text_id))
    body = context.text_facts.get((*scope, sw.get("label_text_id")))
    anchor = marker.get("label_anchor") or ()
    points = marker.get("marker_endpoints") or ()
    if (not sw.get("connect_line_geometry_unique") or not marker.get("marker_handle")
            or not marker.get("port_number_unique") or not line or line.source_block_name
            or line.handle != sw.get("connect_line_handle")
            or not dest or dest.handle != sw.get("connection_handle")
            or not body or body.handle != sw.get("label_handle")
            or not all(is_dxf_visible_text(text) and not is_invisible_text(text) for text in (dest, body))
            or len(points) != 2 or len(anchor) != 2 or None in anchor):
        return None
    ends = [(line.start_x, line.start_y), (line.end_x, line.end_y)]
    sides = [math.dist(anchor, end) <= 0.5 for end in ends]
    if sides[0] == sides[1]:
        return None
    contact = ends[0] if sides[1] else ends[1]
    if min(math.dist(contact, point) for point in points) > marker["contact_tolerance"] + 1e-8:
        return None
    return marker, contact, body


def _panel_pin(pair, owner, texts, rectangles, marker, contact, body):
    from dwg_audit.audit.table_extractor import _is_backplate_model_header, _looks_like_plugin_bay_title

    port = parse_device_port(pair.left_value)
    source = marker.get("nearest_rejected") or {}
    if (not port or port["device"] != body.normalized_text.casefold()
            or source.get("reason") != "same_value_distinct_text"
            or not source.get("handle") or not str(source.get("normalized")).isdigit()
            or int(source["normalized"]) != port["row"]):
        return None
    pins = [
        text for text in texts
        if text.normalized_text == source["normalized"]
        and math.dist((text.insert_x, text.insert_y), (source["x"], source["y"])) <= .001
    ]
    if len(pins) != 1:
        return None
    pin = pins[0]
    panels = [
        panel for panel in rectangles.get(owner, ()) if text_in_panel(pin, panel)
        and min(abs(contact[0] - panel[1]), abs(contact[0] - panel[3])) <= marker["contact_tolerance"]
        and panel[2] < contact[1] < panel[4]
    ]
    if len(panels) != 1:
        return None
    panel = panels[0]
    titles = [text for text in texts if panel_for_header(text, rectangles) == panel
              and (_is_backplate_model_header(text.normalized_text)
                   or _looks_like_plugin_bay_title(text.normalized_text))]
    if len(titles) != 1:
        return None
    title = titles[0]
    slots = [(text, choices) for text in texts if text_in_panel(text, panel)
             and 0 < title.insert_x - text.insert_x <= 8 * title.height
             and abs(text.insert_y - title.insert_y) <= min(text.height, title.height) * .15
             and (choices := _printed_slot_choices(text.normalized_text))]
    if len(slots) != 1 or port["plugin"] not in slots[0][1]:
        return None
    slot, choices = slots[0]
    if pin.insert_y >= title.insert_y or sum(
        text_in_panel(text, panel) and text.insert_y < title.insert_y
        and str(text.normalized_text).isdigit() and int(text.normalized_text) == port["row"] for text in texts
    ) != 1:
        return None
    return pin, {"source": "printed_panel_and_marker", "panel_handle": panel[0],
                 "header_text_id": title.text_id, "slot_text_id": slot.text_id,
                 "printed_slot_choices": choices, "raw_pin_handle": source["handle"]}


def _named_pin(pair, evidence, texts, marker, contact, body):
    sw = evidence["superworks"]
    number = sw.get("port_number") or ""
    if (evidence.get("pin_resolution_method") != "strip_reverse_corroboration"
            or not re.fullmatch(r"[A-Z]", number)
            or pair.left_value.casefold() != f"{body.normalized_text}-{number}".casefold()):
        return None
    start, end = marker["marker_endpoints"]
    if abs(start[1] - end[1]) > .001:
        return None
    named = [text for text in texts if text.normalized_text == number]
    if len(named) != 1:
        return None
    pin = named[0]
    if (not pin.bbox_min_y <= contact[1] <= pin.bbox_max_y
            or abs(pin.insert_x - contact[0]) > 4.0 * pin.height):
        return None
    return pin, {"source": "same_instance_named_marker"}


def verify_native_panel_pins(natives, context):
    eligible = []
    owners = set()
    for pair in natives:
        evidence = pair.evidence
        sw = evidence.get("superworks") or {}
        owner = sw.get("symbol_handle")
        if (not sw.get("physical_marker") or sw.get("instance_path") != f"/{owner}"
                or evidence.get("sw_conflicts") or evidence.get("terminal_identity_conflicts")
                or evidence.get("native_resolution_state") != "AMBIGUOUS"):
            continue
        scope = pair.file_id, pair.sheet_id
        owners.add((*scope, owner))
        eligible.append((pair, scope, owner))
    if not eligible:
        return
    lines = defaultdict(list)
    for (file, sheet, _), line in context.line_facts.items():
        if (file, sheet, virtual_owner(str(line.handle).rpartition(":")[0])) in owners:
            lines[file, sheet].append(line)
    rectangles = {scope: panel_rectangles(items) for scope, items in lines.items()}
    texts = defaultdict(list)
    for (file, sheet, _), text in context.text_facts.items():
        key = file, sheet, virtual_owner(text.handle)
        if key in owners and is_dxf_visible_text(text) and not is_invisible_text(text):
            texts[key].append(text)
    for pair, scope, owner in eligible:
        evidence = pair.evidence
        lead = _physical_leader(pair, evidence, context)
        if not lead:
            continue
        marker, contact, body = lead
        owner_texts = texts[(*scope, owner)]
        match = _panel_pin(pair, owner, owner_texts, rectangles.get(scope, {}), marker, contact, body)
        if match is None:
            match = _named_pin(pair, evidence, owner_texts, marker, contact, body)
        if match:
            pin, trace = match
            evidence["physical_pin_witness"] = {
                **trace, "pin_text_id": pin.text_id, "pin_handle": pin.handle,
                "marker_handle": marker["marker_handle"],
                "connect_line_handle": evidence["superworks"]["connect_line_handle"],
                "destination_text_id": pair.right_text_id,
            }
            evidence.update(component_port_text_id=pin.text_id, independent_pin_verification=True,
                            native_resolution_state="RESOLVED")
            context.counts["native_pins_verified_by_visible_geometry"] += 1
