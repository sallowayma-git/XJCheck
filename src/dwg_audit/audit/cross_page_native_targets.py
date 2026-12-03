"""Evidence for cross-page references to physical pins outside the terminal registry."""
from __future__ import annotations

from collections import defaultdict
import json
import math

from dwg_audit.extract.superworks_semantics import _point_segment_distance


def _contact_key(file_id, contact):
    return file_id, contact["wire_handle"], contact["wire_side"]


def _own_marker(port):
    return port.validation.get("definition_path") == port.instance_path


def _touches_marker(port, contact):
    a = port.start_x, port.start_y
    b = port.end_x, port.end_y
    length = math.dist(a, b)
    return length > 1e-8 and _point_segment_distance(contact["x"], contact["y"], *a, *b) <= length * .05


def _verified_terminal(port):
    validation = port.validation
    return (port.category in {"端子", "装置端子"} and port.endpoint_identity
            and validation.get("handle_resolved") is True
            and validation.get("reciprocal_ok") is True
            and not validation.get("stale_suspect")
            and not {"label_owner_mismatch", "nonreciprocal_pin"}.intersection(port.reason_codes or [])
            and (port.category == "端子" or (port.pin or {}).get("reciprocal_ok") is True))


def _wire_routes_by_pin(rows):
    routes = defaultdict(list)
    for row in rows:
        if row["source_kind"] != "LOGGEN" or row.get("wire_entity_kind") not in {"LINE", "LWPOLYLINE"}:
            continue
        for end in json.loads(row["ends_json"]):
            key = row["file_id"], end.get("terminal_handle"), str(end.get("port_number") or "")
            routes[key].append((row, end))
    return routes


def native_target_ports(data, lines):
    """Yield physical targets, including unresolved pins for truthful reference diagnoses.

    A label/slot identity is bound to the requested marker by LOGGEN and its drawn wire.
    For an unnamed marker, use the uniquely labelled terminal at the other endpoint of
    its single drawn wire. Each marker is evaluated independently of the other pins.
    """
    inserts = getattr(data, "cross_page_native_inserts", ())
    if not inserts:
        return []
    model_lines = {(line.file_id, line.handle): line for line in lines if not line.source_block_name}
    registered = defaultdict(dict)
    unregistered = defaultdict(set)
    for port in data.ports:
        if not _own_marker(port):
            continue
        for contact in port.wire_contacts or ():
            if _touches_marker(port, contact):
                registered[_contact_key(port.file_id, contact)][port.record_id] = port
    for insert in inserts:
        for marker in insert["markers"]:
            for contact in marker["wire_contacts"]:
                key = _contact_key(insert["file_id"], contact)
                unregistered[key].add((insert["insert_handle"], marker["marker_handle"]))
    routes = _wire_routes_by_pin(getattr(data, "wire_route_rows", ()) or ())
    targets = []
    for insert in inserts:
        file_id, handle = insert["file_id"], insert["insert_handle"]
        for marker in insert["markers"]:
            number, marker_handle = marker["number"], marker["marker_handle"]
            target = {
                "record_id": f"XPN:{file_id}:{handle}:{marker_handle}:{number}",
                "file_id": file_id, "sheet_id": insert["sheet_id"], "insert_handle": handle,
                "port_number": number, "category": "", "endpoint_identity": None,
                "native_target": True, "has_wire_contact": bool(marker["wire_contacts"]),
                "target_point": [(a + b) / 2 for a, b in zip(marker["start"], marker["end"])],
                "target_marker_handle": marker_handle,
            }
            targets.append(target)
            contacts = marker["wire_contacts"]
            if len(contacts) != 1:
                target["native_resolution"] = "ambiguous_target_wire" if contacts else "no_target_wire_contact"
                continue
            key = _contact_key(file_id, contacts[0])
            if len(unregistered[key]) != 1:
                target["native_resolution"] = "ambiguous_target_wire"
                continue
            _, wire, side = key
            target["target_wire_handle"] = wire
            endpoint = (file_id, wire, 1 - side)
            peers = registered.get(endpoint, {})
            peer = next(iter(peers.values())) if len(peers) == 1 and not unregistered.get(endpoint) else None
            if peer and _verified_terminal(peer):
                target["wire_peer"] = {
                    "port_id": peer.record_id, "insert_handle": peer.insert_handle,
                    "marker_handle": peer.marker_handle, "label_handle": (peer.label or {}).get("handle"),
                    "pin_handle": (peer.pin or {}).get("handle"), "category": peer.category,
                    "identity": peer.endpoint_identity,
                    "point": list(data.wire_endpoints[(file_id, wire)][1 - side]),
                }

            slot_routes = routes.get((file_id, handle, number), ())
            same_end_ports = registered.get(key, {})
            if number in insert["numbered_text_slots"] or slot_routes:
                # Composite symbols can have a nested, unnamed marker at the exact
                # same wire end. LOGGEN and the reference both name the outer marker.
                if any(not port.instance_path.startswith(f"/{handle}/") or port.endpoint_identity
                       for port in same_end_ports.values()):
                    target["native_resolution"] = "ambiguous_target_wire"
                    continue
                labels = insert["label_handles"]
                slot_texts = insert["numbered_text_slots"].get(number, ())
                if len(slot_routes) > 1 or len(labels) > 1 or len(slot_texts) > 1:
                    target["native_resolution"] = "ambiguous_slot_routes"
                    continue
                if slot_routes:
                    route, end = slot_routes[0]
                    evidence = end.get("symb2") or {}
                    if (wire == route["wire_handle"] and evidence.get("identity") and not evidence.get("rejects")
                            and labels == [evidence.get("label_handle")] and slot_texts == [evidence.get("slot_handle")]
                            and end.get("identity_source") == "symb2_text_slot"):
                        target.update(
                            endpoint_identity=evidence["identity"], category="component_pin",
                            native_resolution="verified_slot", target_wire_record_handle=route["source_handle"],
                            target_label_handle=evidence["label_handle"], target_pin_text_handle=evidence["slot_handle"],
                        )
                        continue
                target["native_resolution"] = "slot_identity_unverified"
                continue

            if same_end_ports:
                target["native_resolution"] = "ambiguous_target_wire"
                continue
            # A geometrically verified LINE reaches a separate named terminal. Do not
            # traverse the target INSERT or infer any relation to its other markers.
            line = model_lines.get((file_id, wire))
            if (line and line.source_entity_type == "LINE" and target.get("wire_peer")
                    and peer.insert_handle != handle):
                target.update(
                    endpoint_identity=peer.endpoint_identity, category=peer.category,
                    native_resolution="verified_wire_peer",
                )
            else:
                target["native_resolution"] = (
                    "ambiguous_wire_peer" if len(peers) > 1 or unregistered.get(endpoint) else "wire_peer_unverified"
                )
    return targets
