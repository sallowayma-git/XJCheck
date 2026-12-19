"""Bind a drawn lead to its own TERMPOINT, then to the other end of one line.

Local slot, enclosure, component pin and wire peer have distinct meanings. None
of these observations creates electrical continuity through a symbol.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import math

from dwg_audit.audit.cross_page_native_targets import _own_marker, _verified_terminal
from dwg_audit.audit.project_symbol_discovery import CONTACT_TOL
from dwg_audit.domain.models import SwPort
from dwg_audit.extract.superworks_semantics import PART_MARKER_GEOMETRY_TOL as EXACT


@dataclass(eq=False, slots=True)
class Pin:
    owner: tuple[str, str, str]
    marker: str
    number: str
    point: tuple[float, float]
    contacts: list
    refs: dict
    registered: SwPort | None

    def touches(self, handle, side):
        return any(c["wire_handle"] == handle and c["wire_side"] == side
                   and math.dist((c["x"], c["y"]), self.point) <= EXACT for c in self.contacts)

    def location(self):
        return dict(insert_handle=self.owner[2], marker_handle=self.marker, local_number=self.number,
                    point=list(self.point), label_reference=self.refs["label_reference"])

    def terminal(self):
        """A registered terminal's own identity, never the source pin's name."""
        port = self.registered
        label = self.refs.get("label")
        if not port or not label or not _verified_terminal(port) or label["handle"] != port.label.get("handle"):
            return None
        if port.category == "端子":
            return label["normalized"] if label["normalized"] == port.endpoint_identity else None
        # An unused display slot on a device terminal may share the single
        # reciprocally named pin of that same terminal, as in the SW extractor.
        named = self.refs["pin_texts"]
        pin = named.get(self.number)
        states = self.refs["pin_references"]
        if (pin is None and states.get(self.number) == "zero" and "invalid" not in states.values()
                and len({p["handle"] for p in named.values()}) == 1):
            pin = next(iter(named.values()))
        if pin and pin["handle"] == port.pin.get("handle"):
            value = label["normalized"] + pin["normalized"]
            if value == port.endpoint_identity:
                return value
        return None


def _cell(point):
    return tuple(math.floor(value / CONTACT_TOL) for value in point)


def _inside(vertices, point):
    # Strict interior: an instance on a common border is not owned by either box.
    sides = []
    for a, b in zip(vertices, vertices[1:] + vertices[:1]):
        sides.append(((b[0] - a[0]) * (point[1] - a[1]) -
                      (b[1] - a[1]) * (point[0] - a[0])) / math.dist(a, b))
    return min(sides) > EXACT or max(sides) < -EXACT


class NativePinIndex:
    """One in-memory page-scoped index over the CAD reader's source facts."""

    def __init__(self, data, lines, scopes):
        self.owners = defaultdict(list)
        self.grid = defaultdict(list)
        self.frames = defaultdict(list)
        self.lines = defaultdict(list)
        refs = getattr(data, "native_symbol_refs", {})

        def add(owner, handle, number, a, b, contacts, registered=None):
            if owner[:2] not in scopes or math.dist(a, b) <= 1e-8:
                return
            center = tuple((x + y) / 2 for x, y in zip(a, b))
            if not all(map(math.isfinite, center)):
                return
            pin = Pin(owner, handle, number, center, contacts, refs.get(owner, {}), registered)
            self.owners[owner].append(pin)
            self.grid[(*owner[:2], *_cell(center))].append(pin)

        for block in getattr(data, "cross_page_native_inserts", ()):
            owner = block["file_id"], block["sheet_id"], block["insert_handle"]
            for mark in block["markers"]:
                add(owner, mark["marker_handle"], mark["number"], mark["start"], mark["end"], mark["wire_contacts"])
        for port in getattr(data, "ports", ()):
            if _own_marker(port):
                add((port.file_id, port.sheet_id, port.insert_handle), port.marker_handle, port.port_number,
                    (port.start_x, port.start_y), (port.end_x, port.end_y), port.wire_contacts, port)
        for frame in getattr(data, "device_frames", ()):
            self.frames[frame["file_id"], frame["sheet_id"]].append(frame)
        nonplanar = getattr(data, "nonplanar_lines", ())
        for line in lines:
            if ((line.file_id, line.sheet_id) in scopes and line.source_entity_type == "LINE"
                    and not line.source_block_name and line.dxf_visible is True
                    and (line.file_id, line.handle) not in nonplanar):
                self.lines[line.file_id, line.sheet_id, line.handle].append(line)

    def at(self, scope, point):
        x, y = _cell(point)
        return [p for i in range(x - 1, x + 2) for j in range(y - 1, y + 2)
                for p in self.grid.get((*scope, i, j), ()) if math.dist(point, p.point) <= CONTACT_TOL]

    def valid(self, pin):
        port = pin.registered
        return (pin.number and pin.refs.get("visible") and pin.marker in pin.refs["point_markers"]
                and (not port or port.instance_path == "/" + pin.owner[2])
                and sum(other.number == pin.number or other.marker == pin.marker
                        for other in self.owners[pin.owner]) == 1)

    def local(self, candidate):
        owner = candidate["file_id"], candidate["sheet_id"], candidate["insert_handle"]
        if candidate["instance_path"] != f'{candidate["definition"]}[{owner[2]}]':
            return None
        point = candidate["coordinates"][0]
        near = [p for p in self.owners.get(owner, ()) if math.dist(point, p.point) <= CONTACT_TOL]
        if len(near) == 1:
            pin = near[0]
            if (self.valid(pin) and not pin.registered and pin.refs["block_name"] == candidate["definition"]
                    and math.dist(point, pin.point) <= EXACT):
                return pin
        return None

    def component(self, pin):
        """Require a separate component label and its own reciprocally named text slot."""
        label = pin.refs.get("label")
        named = pin.refs["pin_texts"]
        text = named.get(pin.number)
        if not label or not text or pin.refs["shared_label"] or label["handle"] == text["handle"]:
            return None
        if sum(t["normalized"] == text["normalized"] for t in named.values()) != 1:
            return None
        anchor = (text["anchor_x"], text["anchor_y"])
        distance = math.dist(anchor, pin.point)
        if distance > text["height"] * 2 or any(
                p is not pin and math.dist(anchor, p.point) <= distance + EXACT for p in self.owners[pin.owner]):
            return None
        return dict(identity=label["normalized"] + "-" + text["normalized"], label_handle=label["handle"],
                    pin_text_handle=text["handle"], pin_text=text["normalized"], label=label["normalized"])

    def line(self, scope, handle):
        matches = self.lines.get((*scope, handle), ())
        if len(matches) != 1:
            return None
        line = matches[0]
        ends = ((line.start_x, line.start_y), (line.end_x, line.end_y))
        if math.dist(*ends) > 2 * EXACT and all(math.isfinite(v) for end in ends for v in end):
            return ends
        return None

    def peer(self, pin, handle, side):
        scope = pin.owner[:2]
        ends = self.line(scope, handle)
        if not ends or side not in (0, 1):
            return None, "wire_missing_or_ambiguous"
        if (not pin.touches(handle, side) or math.dist(ends[side], pin.point) > EXACT
                or self.at(scope, ends[side]) != [pin]):
            return None, "source_contact_unproven"
        far = ends[1 - side]
        peers = self.at(scope, far)
        if len(peers) != 1:
            return None, "competing_peer_markers" if peers else "no_direct_peer_marker"
        other = peers[0]
        if (other.owner == pin.owner or not self.valid(other) or math.dist(other.point, far) > EXACT
                or not other.touches(handle, 1 - side)):
            return None, "peer_contact_unproven"
        return other, None

    def device(self, pin, peer):
        """An enclosure corroborates group membership, never an individual pin number."""
        label = peer.refs.get("label")
        if not label or not peer.registered or peer.registered.category not in {"内部元件", "装置端子"}:
            return None
        if peer.registered.category == "装置端子" and not peer.terminal():
            return None
        own = pin.refs.get("label")
        if own and own["handle"] == label["handle"] and pin.refs["shared_label"]:
            return dict(value=own["normalized"], label_handle=own["handle"], source="shared_label")
        if (pin.refs["label_reference"] not in {"zero", "absent"} or pin.refs["pin_texts"]
                or "invalid" in pin.refs["pin_references"].values()):
            return None
        frames = [f for f in self.frames[pin.owner[:2]] if _inside(f["vertices"], pin.point)]
        if len(frames) != 1:
            return None
        frame = frames[0]
        if (frame["label_handle"] == label["handle"] and frame["value"] == label["normalized"]
                and _inside(frame["vertices"], peer.point)
                and all(_inside(frame["vertices"], p.point) for p in self.owners[pin.owner])):
            return dict(value=frame["value"], label_handle=frame["label_handle"],
                        frame_handle=frame["handle"], source="reciprocal_frame")
        return None

    def bind(self, candidate):
        pin = self.local(candidate)
        if not pin:
            return dict(relation="unresolved", reason="own_marker_unproven")
        result = {**pin.location(), "relation": "pin_only"}
        component = self.component(pin)
        if component:
            result["component"] = component
        contacts = candidate["wire_contacts"]
        if len(contacts) != 1 or "TARGET_WIRE_GEOMETRY_VERIFIED" not in candidate["reason_codes"]:
            return {**result, "reason": "no_unique_drawn_lead"}
        hit = contacts[0]
        handle, side = hit["wire_handle"], hit["wire_side"]
        if math.dist(candidate["coordinates"][0], (hit["x"], hit["y"])) > EXACT:
            return {**result, "reason": "source_contact_unproven"}
        peer, reason = self.peer(pin, handle, side)
        if not peer:
            return {**result, "reason": reason}
        endpoint = peer.location()
        identity = peer.terminal()
        if peer.registered:
            endpoint.update(port_id=peer.registered.record_id, category=peer.registered.category)
        if identity:
            endpoint.update(identity=identity, label_handle=peer.refs["label"]["handle"],
                            pin_text_handle=peer.registered.pin.get("handle"))
        result.update(wire_handle=handle, wire_side=side, peer=endpoint,
                      relation="terminal_attachment" if identity else "physical_contact")
        device = self.device(pin, peer)
        if device:
            result.update(device=device, relation="device_internal")
        return result


def _peer_checks(pairs, index, routes):
    """Corroborate a named peer on another drawing. Do not join its contacts."""
    from dwg_audit.audit.native_branches import _native_connection_anchor
    from dwg_audit.audit.native_component_nets import _anchor_site, _page_pointers

    pointers = _page_pointers(routes)
    drawings, anchors = defaultdict(list), defaultdict(list)
    for pair in pairs:
        if pair.status != "pass" or pair.confidence < .95 or not pair.left_value or not pair.right_value:
            continue
        evidence = pair.evidence or {}
        if (evidence.get("sw_conflicts") or evidence.get("sw_wire_route_conflict")
                or evidence.get("terminal_identity_conflicts")
                or evidence.get("recognition_state") not in (None, "RESOLVED")):
            continue
        if pair.pair_kind == "component_mapping" and evidence.get("physical_identity_binding"):
            if _native_connection_anchor(pair):
                site = _anchor_site(pair, pointers)
                if site:
                    anchors[frozenset((pair.left_value, pair.right_value))].append((pair, site))
            continue
        if (pair.pair_kind != "wire_component_mapping" or evidence.get("source") != "superworks"
                or (evidence.get("view_scope") or {}).get("view") != "schematic"):
            continue
        native = evidence.get("superworks") or {}
        for side, value, other in (("left", pair.left_value, pair.right_value),
                                   ("right", pair.right_value, pair.left_value)):
            end = native.get(side) or {}
            owner = pair.file_id, pair.sheet_id, end.get("symbol_handle")
            if (end.get("wire_touched") is not True or end.get("competing_ports")
                    or end.get("candidate_values") != [value] or end.get("value") != value):
                continue
            for pin in index.owners.get(owner, ()):
                if (pin.registered and end.get("port_ids") == [pin.registered.record_id]
                        and index.valid(pin) and pin.terminal() == value):
                    drawings[(*owner, value)].append((pair, other, pin.marker))
    checks = defaultdict(list)
    for key, observed in drawings.items():
        for local, other, marker in observed:
            matches = []
            for remote, site in anchors[frozenset((key[-1], other))]:
                if remote.file_id == local.file_id or remote.sheet_id == local.sheet_id or site[0] != local.file_id:
                    continue
                # A second page must point into one actual terminal of this very
                # wire. Matching printed endpoint names alone cannot establish that.
                native = local.evidence["superworks"]
                if not any((native.get(side) or {}).get("symbol_handle") == site[1]
                           and native[side].get("value") == site[3] for side in ("left", "right")):
                    continue
                if any(p.registered and p.registered.record_id == site[2] and index.valid(p)
                       and p.terminal() == site[3] for p in index.owners.get((*key[:2], site[1]), ())):
                    matches.append((remote, site[2]))
            if len(matches) == 1:
                remote, pointer = matches[0]
                checks[key].append(dict(kind="peer_mapping", local_pair_id=local.pair_id,
                    local_marker=marker, file_id=remote.file_id, sheet_id=remote.sheet_id,
                    pair_id=remote.pair_id, other=other, reference_port_id=pointer))
    return checks


def _strip_check(link, binding):
    peer = binding["peer"]
    stated = link.get("wire_peer") or {}
    return (link.get("native_resolution") == "verified_wire_peer" and link.get("relation") == "continuity_conn"
            and link.get("target_wire_contact") is True and link.get("target_identity") == peer["identity"]
            and link.get("target_marker_handle") == binding["marker_handle"]
            and link.get("target_wire_handle") == binding["wire_handle"]
            and link.get("ref_port_number") == binding["local_number"]
            and link.get("supporting_pair_ids") and link.get("far_values") == [peer["identity"]]
            and all(stated.get(k) == peer.get(k) for k in ("insert_handle", "marker_handle", "port_id", "identity"))
            and stated.get("label_handle") == peer["label_handle"]
            and stated.get("pin_handle") == peer["pin_text_handle"])


def bind_candidates(candidates, data, lines, pairs, cross_page, *, primitives=(), texts=(), pages=()):
    if not candidates or not getattr(data, "native_symbol_refs", None):
        return
    index = NativePinIndex(data, lines, {(c["file_id"], c["sheet_id"]) for c in candidates})
    checks = _peer_checks(pairs, index, data.wire_route_rows)
    from dwg_audit.audit.native_component_nets import NativeContactRecords, compare_component_nets
    records = NativeContactRecords(data, index)
    proofs = [json.loads(r["component_net_json"]) for r in data.wire_route_rows if r.get("component_net_json")]
    branches = {}
    for proof, view, rows, status in compare_component_nets(proofs, pairs, data.wire_route_rows):
        branches[proof["file_id"], proof["sheet_id"], proof["insert_handle"], proof.get("marker_handle")] = (
            proof, dict(status=status, view_sheet_id=view.sheet_id, view_pair_id=view.pair_id,
                        view_target=view.right_value, row_sheet_id=rows[0].sheet_id, row_target=rows[0].left_value,
                        row_mismatch=proof.get("row_mismatch"), row_pair_ids=[r.pair_id for r in rows]))
    references = defaultdict(list)
    for link in (cross_page or {}).get("links", ()):
        if (link.get("strip_file_id") != link.get("target_file_id")
                and link.get("strip_sheet_id") != link.get("target_sheet_id")):
            references[link.get("target_file_id"), link.get("target_sheet_id"), link.get("ref_handle")].append(link)
    for candidate in candidates:
        binding = index.bind(candidate)
        candidate["pin_binding"] = binding
        scope = candidate["file_id"], candidate["sheet_id"]
        branch = branches.get((*scope, candidate["insert_handle"], binding.get("marker_handle")))
        if branch:
            proof, comparison = branch
            if proof["reason"]:
                binding["branch_review"] = proof["reason"]
                if proof["reason"] == "component_text_unverified":
                    binding.pop("component", None)
            elif (binding.get("component") == proof["component"] and binding.get("wire_handle") == proof["wire_handle"]
                    and binding.get("peer", {}).get("identity") in proof["paths"]):
                binding.update(relation="component_net", net=dict(record_id=proof["record_id"],
                               source_handle=proof["source_handle"], paths=proof["paths"], comparison=comparison,
                               wire_handles=proof["wire_handles"], segments=proof["segments"]))
        peer = binding.get("peer") or {}
        if peer and (record := records.check(scope, binding)):
            binding["native_route"] = record
        if not peer.get("identity"):
            continue
        other_pages = [r for r in checks.get((*scope, peer["insert_handle"], peer["identity"]), ())
                       if r["local_marker"] != peer["marker_handle"]]
        for link in references.get((*scope, candidate["insert_handle"]), ()):
            if _strip_check(link, binding):
                other_pages.append(dict(kind="strip_reference", file_id=link["strip_file_id"],
                    sheet_id=link["strip_sheet_id"], link_id=link["link_id"], other=link["strip_identity"]))
        if other_pages:
            binding["peer_cross_checks"] = sorted(other_pages, key=lambda r: (r["sheet_id"], r["kind"], r["other"]))
    if primitives:
        from dwg_audit.audit.contact_roles import describe_contacts
        describe_contacts(candidates, index, records, primitives=primitives, texts=texts,
                          pairs=pairs, pages=pages, data=data)
    from dwg_audit.audit.lead_evidence import trace_candidates
    trace_candidates(candidates, index, data, pairs, cross_page, primitives=primitives)
