"""Physical lead evidence for the coverage queue, independent of model scores.

A local contact, an apparatus terminal and an electrical equivalence class
are three different things. The independent drawing walk knows nothing about
record membership. A record can corroborate a walk, never extend it.
"""
from __future__ import annotations

from collections import defaultdict, deque
import json
import logging
import math

from dwg_audit.audit.drawn_connector_paths import _NON_WIRE_LAYERS
from dwg_audit.audit.native_branch_nets import _SchematicGeometry, _path
from dwg_audit.audit.native_component_nets import NativeContactRecords, _component_matches, _geometry, _named_pin
from dwg_audit.audit.native_pin_binding import EXACT
from dwg_audit.audit.project_symbol_discovery import CONTACT_TOL
from dwg_audit.audit.superworks_wire_walk import point_segment_distance
from dwg_audit.extract.superworks_loggen import _parse_cross_label


def _location(pin):
    port = pin.registered
    return dict(**pin.location(), identity=pin.terminal(), port_id=port.record_id, category=port.category,
                label_handle=pin.refs["label"]["handle"], pin_text_handle=port.pin.get("handle"))


def _registered(index, scope, end):
    if (end.get("file_id") != scope[0] or end.get("terminal_handle_kind") != "INSERT"
            or end.get("status") != "resolved" or end.get("identity_source") != "sw_port"
            or not end.get("device") or not end.get("seq") or not end.get("terminal_handle")
            or not end.get("port_number") or end["device"] + end["seq"] != end.get("identity")):
        return None
    pin = _named_pin(index, scope, end)
    if (pin and pin.registered and pin.terminal() == end["identity"]
            and pin.registered.category == end.get("category")
            and end.get("port_ids") == [pin.registered.record_id]):
        return pin


def _consistent_pairs(item, pairs, route, peer):
    """Geometric pairs can lack a local name. A different name is a veto."""
    scope = item["file_id"], item["sheet_id"]
    binding = item["pin_binding"]
    component = binding.get("component")
    observed = item["native_evidence"].get("pairs", [])
    if component and len(observed) != 1:
        return False
    for ref in observed:
        rows = pairs.get((*scope, ref["id"]), ())
        if len(rows) != 1:
            return False
        pair = rows[0]
        evidence = pair.evidence or {}
        if (pair.status != ref["status"] or evidence.get("sw_conflicts")
                or evidence.get("sw_wire_route_conflict") or evidence.get("terminal_identity_conflicts")
                or pair.status not in ("pass", "review")):
            return False
        values = [v for v in (pair.left_value, pair.right_value) if v]
        if not component:
            if (pair.pair_kind != "ordinary_pair" or values != [peer.terminal()] or pair.status != "review"
                    or pair.rationale not in ("missing left candidate", "missing right candidate")):
                return False
            continue
        check = evidence.get("sw_wire_route") or {}
        if (pair.pair_kind != "wire_component_mapping" or evidence.get("source") != "superworks"
                or set(values) != {component["identity"], peer.terminal()} or len(set(values)) != 2
                or pair.pair_id != route.get("admitted_pair_id") or check.get("wire_confirmed") is not True
                or check.get("record_id") != route["record_id"] or check.get("wire_handle") != binding["wire_handle"]
                or check.get("review_reasons") != ["pin_identity_symb2_text_slot"]
                or pair.rationale != "pin_identity_symb2_text_slot"):
            return False
        for name, value in (("left", pair.left_value), ("right", pair.right_value)):
            end = (evidence.get("superworks") or {}).get(name) or {}
            if end.get("candidate_values") != [value] or end.get("value") != value or end.get("competing_ports"):
                return False
            if value == component["identity"]:
                if (end.get("symbol_handle") != binding["insert_handle"]
                        or end.get("port_number") != binding["local_number"]
                        or end.get("label_handle") != component["label_handle"]
                        or end.get("pin_handle") != component["pin_text_handle"]):
                    return False
            elif (end.get("symbol_handle") != peer.owner[2] or end.get("wire_touched") is not True
                  or end.get("port_ids") != [peer.registered.record_id]):
                return False
    return True


def _ends(segment):
    return segment[:2], segment[2:]


def _overlaps_edge(segment, edge):
    """A coincident polyline edge is ambiguous. A simple crossing is not a joint."""
    a, b = _ends(segment)
    length = math.dist(a, b)
    dx, dy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    offsets = [(p[0] - a[0], p[1] - a[1]) for p in _ends(edge)]
    if any(abs(x * dy - y * dx) > EXACT for x, y in offsets):
        return False
    low, high = sorted(x * dx + y * dy for x, y in offsets)
    return min(length, high) - max(0, low) > EXACT


class _Drawing:
    """Whole-page CONNECT geometry, without record ownership or named destinations."""

    def __init__(self, index, dots, scope):
        lines = [dict(handle=h, line_id=h, start_x=l.start_x, start_y=l.start_y, end_x=l.end_x, end_y=l.end_y)
                 for (file, sheet, h), rows in index.lines.items() if (file, sheet) == scope and len(rows) == 1
                 for l in rows if l.layer.upper() == "CONNECT"]
        visible = [dict(handle=d.handle, x=d.x, y=d.y) for d in dots
                   if (d.file_id, d.sheet_id) == scope and d.validation.get("visible_planar") is True]
        page = _SchematicGeometry(lines, (), visible, minimum_length=0)
        self.lines = page.lines
        self.dots = dict(page.dots)
        self.neighbors = page.neighbors(tolerance=EXACT)
        self.index = index
        self.scope = scope

    def walk(self, seed, *, limit=4096):
        # No partial answer on overflow, even if a marker was found earlier.
        if seed not in self.lines:
            return "unavailable", {}, {}
        links = {seed: (None, None)}
        todo = deque([seed])
        targets = defaultdict(list)
        while todo:
            if len(links) >= limit:
                return "limit", {}, {}
            handle = todo.popleft()
            for side, point in enumerate(_ends(self.lines[handle])):
                for pin in self.index.at(self.scope, point):
                    port = pin.registered
                    if (port and port.category in ("端子", "装置端子")
                            and port.instance_path == "/" + pin.owner[2] and math.dist(point, pin.point) <= EXACT):
                        targets[pin].append((handle, side))
            for other, dot in self.neighbors(handle):
                if other not in links:
                    links[other] = (handle, dot)
                    todo.append(other)
        return "complete", links, targets

    def path(self, links, target):
        steps = _path(links, target)
        path = []
        for i, step in enumerate(steps):
            handle = step["line_id"]
            dot = steps[i + 1]["junction_handle"] if i + 1 < len(steps) else None
            data = dict(handle=handle, segment=list(self.lines[handle]), junction=dot)
            if dot:
                data["junction_point"] = list(self.dots[dot])
            path.append(data)
        return path


def _destination(pin):
    # Resolve names only after the geometric search has returned every marker.
    return dict(**pin.location(), port_id=pin.registered.record_id, identity=pin.terminal())


class _Page:
    def __init__(self, index, dots, scope):
        self.geometry = _geometry(index, dots, scope)
        self.neighbors = self.geometry.neighbors(tolerance=EXACT)
        self.handles = {line: h for h, line in self.geometry.line_id_by_handle.items()}
        self.dots = dict(self.geometry.dots)

    def path(self, links, seed, target, arrival):
        # The search is rooted at the named terminal. Reverse only the order
        # for display. Each entry retains the junction toward the terminal.
        steps = _path(links, seed)
        segments = []
        for step in reversed(steps):
            line = step["line_id"]
            segments.append(dict(handle=self.handles[line], segment=list(self.geometry.lines[line]),
                                 junction=step["junction_handle"]))
        ends = _ends(self.geometry.lines[target])
        point = ends[arrival]
        start = ends[1 - arrival]
        # Start the independent direction check at the last actual junction.
        # A long bus with many taps must not be treated as a single diagonal.
        distances = [start]
        for line in links:
            if line == target:
                continue
            for adjacent, dot in self.neighbors(line):
                if adjacent == target and dot and math.dist(self.dots[dot], point) > EXACT:
                    distances.append(self.dots[dot])
        return segments, list(min(distances, key=lambda q: math.dist(q, point)))


class LeadEvidence:
    def __init__(self, index, data, pairs, *, primitives=(), cross_page=None):
        self.index = index
        self.pages = {}
        self.drawings = {}
        self.dots = data.connect_dots
        self.records = NativeContactRecords(data, index)
        self.routes = defaultdict(list)
        self.pairs = defaultdict(list)
        self.networks = {}
        self.continuous = getattr(data, "continuous_lines", ())
        self.primitives = primitives
        self.edges = {}
        self.strip_rows = defaultdict(list)
        self.strip_links = defaultdict(list)
        for row in getattr(data, "strip_rows", ()):
            self.strip_rows[row.file_id, row.sheet_id, row.record_id].append(row)
        for link in (cross_page or {}).get("links", ()):
            self.strip_links[link.get("target_file_id"), link.get("target_sheet_id"),
                             link.get("target_port_id")].append(link)
        for row in data.wire_route_rows:
            if row.get("source_kind") == "LOGGEN":
                for handle in json.loads(row.get("wire_handles_json") or "[]"):
                    self.routes[row["file_id"], row["sheet_id"], handle].append(row)
        for pair in pairs:
            self.pairs[pair.file_id, pair.sheet_id, pair.pair_id].append(pair)

    def compare(self, item, trace):
        hits = item.get("wire_contacts") or []
        if len(hits) != 1 or hits[0].get("wire_side") not in (0, 1):
            return
        scope = item["file_id"], item["sheet_id"]
        seed = hits[0]["wire_handle"]
        if scope not in self.drawings:
            self.drawings[scope] = _Drawing(self.index, self.dots, scope)
        drawing = self.drawings[scope]
        status, links, targets = drawing.walk(seed)
        reached = {p.registered.record_id: p for p in targets}
        trace["geometry"] = dict(status=status, wire_handles=sorted(links),
                                 terminals=[_destination(reached[k]) for k in sorted(reached)])

        # PART2 addresses, never the direction model or nearby text, define this set.
        records = self.routes.get((*scope, seed), ())
        declared = {}
        members = set()
        for record in records:
            members.update(json.loads(record["wire_handles_json"]))
            for end in json.loads(record["ends_json"]):
                if end.get("file_id") != scope[0] or end.get("terminal_handle_kind") != "INSERT":
                    continue
                pin = _named_pin(self.index, scope, end)
                if pin and pin.registered and pin.registered.category in ("端子", "装置端子"):
                    declared[pin.registered.record_id] = pin
        cad = dict(record_count=len(records), wire_handles=sorted(members),
                   terminals=[_destination(declared[k]) for k in sorted(declared)])
        if len(records) == 1:
            route = records[0]
            cad.update(record_id=route.get("record_id"), source_handle=route.get("source_handle"),
                       end_count=route.get("end_count"))
        trace["cad"] = cad
        if not reached:
            # A direct line may end on an unnumbered switch pin. Do not
            # project a terminal across the switch or add it to either set.
            if not declared and len(links) == 1 and trace.get("reason") == "missing_peer_number":
                pin = self.index.local(item)
                if pin:
                    other, reason = self.index.peer(pin, seed, hits[0]["wire_side"])
                    if other and not reason:
                        trace["geometry"]["direct_pin"] = other.location()
                        trace["comparison"] = "geometry"
            return
        if not declared:
            trace["comparison"] = "geometry"
        elif reached.keys() != declared.keys() or len(records) != 1:
            trace["comparison"] = "conflict"
        else:
            trace["comparison"] = "agree"
            if (trace["status"] == "review" and len(reached) == 1 and len(targets) == 1
                    and trace["reason"] in {"direct_proof_missing", "foreign_branch", "record_number_mismatch"}):
                peer, = targets
                proof = self._physical_proof(item, drawing, links, targets[peer], records[0], peer)
                if proof:
                    trace.update(proof)
                    trace["previous_reason"] = trace.pop("reason")

    def _physical_proof(self, item, drawing, links, arrivals, route, peer):
        """Prove only a physical destination. No inference about device ownership."""
        scope = drawing.scope
        pin = self.index.local(item)
        hit, = item["wire_contacts"]
        seed, side = hit["wire_handle"], hit["wire_side"]
        binding = item["pin_binding"]
        native = item["native_evidence"]
        start = _ends(drawing.lines[seed])[side]
        if (not pin or pin.owner == peer.owner or not item.get("in_audit_scope")
                or "TARGET_WIRE_GEOMETRY_VERIFIED" not in item["reason_codes"]
                or self.index.at(scope, start) != [pin] or math.dist(pin.point, start) > EXACT
                or not pin.touches(seed, side) or math.dist(start, (hit["x"], hit["y"])) > EXACT
                or binding.get("marker_handle") != pin.marker or binding.get("local_number") != pin.number
                or native.get("terminal_handle") != pin.marker or native.get("port_number") not in (pin.number, None)
                or not native.get("wire_id") or native.get("wire_handle") != seed
                or (item.get("evidence") or {}).get("competing_primitives")
                or binding.get("branch_review") or (binding.get("contact_role") or {}).get("reference_conflict")):
            return None
        ends = json.loads(route["ends_json"])
        handles = json.loads(route["wire_handles_json"])
        # A duplicate slot or a component-only text resolution cannot substitute
        # for one unambiguous registered PART2 destination.
        if (not route.get("record_id") or not route.get("source_handle") or route.get("end_count") != 1
                or len(ends) != 1 or _registered(self.index, scope, ends[0]) is not peer
                or len(arrivals) != 1 or sorted(handles) != sorted(links)
                or any(self.routes[*scope, h] != [route] for h in handles)
                or not _consistent_pairs(item, self.pairs, route, peer)):
            return None
        target, arrival = arrivals[0]
        end = _ends(drawing.lines[target])[arrival]
        if (self.index.at(scope, end) != [peer] or not peer.touches(target, arrival)
                or binding.get("peer") and binding["peer"] != _location(peer)):
            return None
        ref = _parse_cross_label(route.get("lineno_raw") or "")
        if not ref or ref["page_no"] or ref["page_name"]:
            return None
        # LINENO can point to another tap. In that case require its exact
        # witnessed contact on the same walk, never a similarly numbered pin.
        address = ref["handle"], ref["port_number"]
        if address == (pin.owner[2], pin.number):
            reference = "local"
        elif address == (peer.owner[2], peer.number):
            reference = "peer"
        else:
            if address[0] in (pin.owner[2], peer.owner[2]):
                return None
            anchor = _named_pin(self.index, scope, dict(terminal_handle=address[0], port_number=address[1]))
            if not anchor or not any(
                    anchor.touches(h, i) and math.dist(anchor.point, p) <= EXACT
                    and self.index.at(scope, p) == [anchor]
                    for h in links for i, p in enumerate(_ends(drawing.lines[h]))):
                return None
            reference = "branch"
        return dict(status="verified", scope="physical_lead", proof="geometry_and_record", reference=reference,
                    record_id=route["record_id"], source_handle=route["source_handle"], wire_handles=handles,
                    departure=list(start), arrival_side=arrival, peer=_location(peer), path=drawing.path(links, target),
                    electrical_union_eligible=False)

    def _trace(self, page, scope, route, handles, peer):
        """Validate the whole record, then admit only paths with drawn continuity."""
        geometry = page.geometry
        terminal = [(h["wire_handle"], h["wire_side"]) for h in peer.contacts
                    if h["wire_handle"] in handles and peer.touches(h["wire_handle"], h["wire_side"])]
        if len(terminal) != 1 or any(self.routes[*scope, h] != [route] for h in handles):
            return "competing_wire_records"
        handle, side = terminal[0]
        members = {geometry.line_id_by_handle.get(h) for h in handles}
        if None in members or len(members) != len(handles):
            return "record_wires_missing"
        target = geometry.line_id_by_handle[handle]
        if (side not in (0, 1) or math.dist(_ends(geometry.lines[target])[side], peer.point) > EXACT
                or self.index.at(scope, peer.point) != [peer]):
            return "peer_contact_unproven"
        links = geometry.predecessors(target, neighbors=page.neighbors)
        if not set(links) <= members:
            return "undeclared_branch"
        sites = {}
        unverified = None
        for line in sorted(members):
            segment = geometry.lines[line]
            hit = []
            for side, point in enumerate(_ends(segment)):
                nearby = self.index.at(scope, point)
                if not nearby:
                    continue
                if len(nearby) != 1:
                    return "competing_peer_markers"
                pin, = nearby
                if (not self.index.valid(pin) or math.dist(point, pin.point) > EXACT
                        or not pin.touches(page.handles[line], side) or pin in sites):
                    return "branch_contact_unproven"
                if pin is not peer and (pin.registered or not self.index.device(pin, peer)):
                    unverified = "foreign_branch"
                sites[pin] = line
                hit.append(side)
            if line not in links:
                # A T drawn exactly to the trunk but lacking a visible dot is
                # isolated. Never use it to support another path or vice versa.
                # A real gap, missing segment or foreign network invalidates the
                # membership check for the whole record.
                if len(hit) != 1 or any(other != line for other, _ in page.neighbors(line)):
                    return "record_wires_disconnected"
                other = _ends(segment)[1 - hit[0]]
                if sum(point_segment_distance(other, geometry.lines[k]) <= EXACT for k in links) != 1:
                    return "record_wires_disconnected"
        if unverified:
            return unverified
        if sites.get(peer) != target:
            return "peer_contact_unproven"
        reference = _parse_cross_label(route.get("lineno_raw") or "")
        if (not reference or reference["page_no"] or reference["page_name"] or not any(
                (p.owner[2], p.number) == (reference["handle"], reference["port_number"]) and line in links
                for p, line in sites.items())):
            return "route_reference_mismatch"
        return links, target, sites, terminal[0][1]

    def _direct(self, item, route, pin, peer, ends):
        binding = item["pin_binding"]
        component = binding.get("component")
        if component and binding["relation"] == "terminal_attachment" and len(ends) == 2:
            other = [e for e in ends if e.get("terminal_handle") == pin.owner[2]
                     and e.get("port_number") == pin.number and e.get("file_id") == pin.owner[0]
                     and e.get("terminal_handle_kind") == "INSERT" and not e.get("category")]
            return (len(other) == 1 and _component_matches(other[0], component, component["identity"])
                    and route.get("wire_handle") == binding["wire_handle"])
        trust = binding.get("native_route") or {}
        return (not component and len(ends) == 1 and binding["relation"] == "device_internal"
                and binding.get("device") and self.index.device(pin, peer) == binding["device"]
                and trust.get("record_id") == route["record_id"] and trust.get("status") == "verified")

    def _confirmed_net(self, item, route, pin, named, handles):
        """Reuse a fully traced branch checked against two independent views.

        Only its direct lead is being assessed. Other members retain their own
        identities and can veto the decision through the global audit.
        """
        b = item["pin_binding"]
        net = b["net"]
        check = net["comparison"]
        proof = json.loads(route.get("component_net_json") or "{}")
        names = {p.terminal() for p in named}
        direct = [p for p in named if _location(p) == b["peer"]]
        if (check.get("status") != "confirmed" or check.get("row_mismatch")
                or len({check["view_sheet_id"], check["row_sheet_id"], item["sheet_id"]}) != 3
                or not check.get("view_pair_id") or not check.get("row_pair_ids")
                or not proof or proof.get("reason") or proof.get("electrical_union_eligible") is not False
                or proof.get("component") != b.get("component") or proof.get("insert_handle") != pin.owner[2]
                or proof.get("marker_handle") != pin.marker or proof.get("wire_handle") != b["wire_handle"]
                or net["record_id"] != route["record_id"] or net["source_handle"] != route["source_handle"]
                or len(names) < 2 or len(names) != len(named) or len(named) != route["end_count"] - 1
                or names != set(net["paths"]) or sorted(handles) != sorted(net["wire_handles"])
                or any(self.routes[*pin.owner[:2], h] != [route] for h in handles)
                or len(direct) != 1 or item["native_evidence"].get("pairs")):
            return "multiple_terminals"
        segment = self.index.line(pin.owner[:2], b["wire_handle"])
        if not segment:
            return "wire_missing_or_ambiguous"
        path = [dict(handle=b["wire_handle"], segment=[*segment[0], *segment[1]], junction=None)]
        return dict(status="verified", scope="component_pin", record_id=route["record_id"],
                    source_handle=route["source_handle"], wire_handles=handles, path=path,
                    departure=list(segment[b["wire_side"]]), arrival_side=1 - b["wire_side"],
                    peer=b["peer"], cross_checked=True, electrical_union_eligible=False)

    def _peer_gap(self, item):
        """Show the measured offset from a declared marker without snapping to it."""
        scope = item["file_id"], item["sheet_id"]
        hit, = item["wire_contacts"]
        handle = hit["wire_handle"]
        records = self.routes.get((*scope, handle), ())
        ends = self.index.line(scope, handle)
        if len(records) != 1 or not ends or records[0].get("end_count") != 1:
            return None
        declared = json.loads(records[0]["ends_json"])
        if len(declared) != 1 or not (peer := _registered(self.index, scope, declared[0])):
            return None
        point = ends[1 - hit["wire_side"]]
        distance = math.dist(peer.point, point)
        if distance > EXACT and self.index.at(scope, point) == [peer]:
            gap = dict(endpoint=list(point), marker=list(peer.point), distance=round(distance, 6),
                       registered=peer.terminal(), wire_handle=handle)
            # A common translation at a second, independent contact suggests
            # what to inspect. It never closes the gap or changes the endpoint.
            delta = tuple(a - b for a, b in zip(peer.point, point))
            for other_pin in self.index.owners[peer.owner]:
                if (other_pin is peer or not self.index.valid(other_pin) or len(other_pin.contacts) != 1
                        or other_pin.terminal() != peer.terminal()):
                    continue
                other_hit, = other_pin.contacts
                wire, side = other_hit["wire_handle"], other_hit["wire_side"]
                line = self.index.line(scope, wire)
                if (not line or wire == handle or side not in (0, 1)
                        or self.index.at(scope, line[side]) != [other_pin]):
                    continue
                offset = tuple(a - b for a, b in zip(other_pin.point, line[side]))
                if math.dist(delta, offset) <= 1e-6 and math.hypot(*offset) > EXACT:
                    gap["same_offset"] = dict(wire_handle=wire, marker=list(other_pin.point), endpoint=list(line[side]),
                                              dx=round(delta[0], 6), dy=round(delta[1], 6))
                    break
            review = dict(status="review", reason="peer_gap", gap=gap)
            port = peer.registered
            length = math.hypot(port.end_x - port.start_x, port.end_y - port.start_y)
            gap["marker_length"] = length
            # Only a single, independently identified terminal may be considered.
            # The actual line still ends at point. No geometric edge is added.
            if not (math.isfinite(length) and distance <= .015 * length):
                return review
            if .015 * length > CONTACT_TOL and any(
                    p is not peer and math.dist(p.point, point) <= .015 * length
                    for owner, pins in self.index.owners.items() if owner[:2] == scope for p in pins):
                return review
            binding = item["pin_binding"]
            pin = self.index.local(item)
            route, = records
            native = item.get("native_evidence") or {}
            if (not pin or not item.get("in_audit_scope") or not native.get("wire_id")
                    or native.get("terminal_handle") != pin.marker or native.get("port_number") not in (pin.number, None)
                    or native.get("wire_handle") != handle or (item.get("evidence") or {}).get("competing_primitives")
                    or binding.get("branch_review") or (binding.get("contact_role") or {}).get("reference_conflict")
                    or binding.get("component") or pin.owner == peer.owner
                    or not route.get("source_handle") or not route.get("record_id")
                    or json.loads(route["wire_handles_json"]) != [handle]):
                return review
            check = self.records.check(scope, dict(binding, wire_handle=handle, peer=_location(peer)))
            if not check or check["status"] != "verified" or check["record_id"] != route["record_id"]:
                return review
            # An ordinary strip terminal cannot establish a shared enclosure.
            # Require an explicit LOGGEN pointer to the local slot instead,
            # and attest only the physical direction of this single LINE.
            internal = self.index.device(pin, peer)
            if not internal and (port.category != "端子" or check.get("reference") != "local"
                                 or pin.refs.get("label_reference") not in {"zero", "absent"}
                                 or pin.refs.get("pin_texts") or "invalid" in pin.refs["pin_references"].values()):
                return review
            if scope not in self.pages:
                self.pages[scope] = _Page(self.index, self.dots, scope)
            page = self.pages[scope]
            seed = page.geometry.line_id_by_handle.get(handle)
            if not seed or any(other != seed for other, _ in page.neighbors(seed)):
                return dict(review, reason="undeclared_branch" if seed else "wire_missing_or_ambiguous")
            if not _consistent_pairs(item, self.pairs, route, peer):
                return dict(review, reason="conflicting_pairs")
            gap.update(unique=True, declared_id=port.record_id)
            return dict(status="offset", scope="internal_lead" if internal else "physical_lead",
                        gap=gap, peer=_location(peer), reference=check["reference"],
                        record_id=route["record_id"], source_handle=route["source_handle"],
                        wire_handles=[handle], path=[dict(handle=handle, segment=[*ends[0], *ends[1]], junction=None)],
                        departure=list(ends[hit["wire_side"]]), arrival_side=1 - hit["wire_side"],
                        electrical_union_eligible=False)

    def _strip_pointer(self, scope, peer, check):
        """Verify the terminal strip's own row and pointer, not just the printed name."""
        rows_for_pin = self.strip_links.get((*scope, peer.registered.record_id), ())
        # A confirmed equivalence group can list several rows on a branch.
        # Those memberships do not claim the individual wire end.
        links = [r for r in rows_for_pin if not (
            r.get("relation") == "continuity_group" and r.get("equivalence")
            and r.get("covers_target") is False and not r.get("candidate")
            and r.get("target_identity") == peer.terminal())]
        if len(links) != 1:
            return None
        link, = links
        page = link["strip_file_id"], link["strip_sheet_id"]
        if (page[0] in (scope[0], check["file_id"]) or page[1] in (scope[1], check["sheet_id"])
                or link.get("relation") != "continuity_conn" or link.get("covers_target") is not True
                or link.get("target_wire_contact") is not True or link.get("candidate")
                or link.get("ref_handle") != peer.owner[2] or link.get("ref_port_number") != peer.number
                or link.get("target_identity") != peer.terminal() or link.get("strip_identity") != check["other"]):
            return None
        rows = self.strip_rows.get((*page, link.get("strip_record_id")), ())
        if len(rows) != 1:
            return None
        row, = rows
        proof = row.validation
        if (proof.get("reciprocal_ok") is not True or proof.get("handle_resolved") is not True
                or proof.get("header_mismatch") is not False or row.endpoint_identity != check["other"]
                or row.row_handle != link.get("strip_row_handle")
                or not any(r.get("reciprocal_ok") and r.get("handle") == peer.owner[2]
                           and r.get("port_number") == peer.number and r.get("text_handle") == link.get("ref_text_handle")
                           for r in row.cross_page_refs)
                or not any(c.get("reciprocal_ok") and c.get("normalized") == peer.terminal() for c in row.connections)):
            return None
        matches = []
        for key in link["supporting_pair_ids"]:
            for pair in self.pairs.get((*page, key), ()):
                if {pair.left_value, pair.right_value} != {row.endpoint_identity, peer.terminal()}:
                    continue
                evidence = pair.evidence or {}
                if (pair.status != "pass" or evidence.get("sw_conflicts")
                        or evidence.get("sw_wire_route_conflict") or evidence.get("terminal_identity_conflicts")):
                    return None
                matches.append(key)
        if matches:
            return dict(sheet_id=page[1], row=row.row_handle, name=row.endpoint_identity, pair_ids=matches)

    def _polyline_edges(self, scope):
        if scope not in self.edges:
            edges = []
            for primitive in self.primitives:
                if ((primitive.file_id, primitive.sheet_id) != scope or not primitive.visible
                        or primitive.layout_name != "Model" or primitive.primitive_kind != "LINE"
                        or primitive.source_entity_type not in ("LWPOLYLINE", "POLYLINE")):
                    continue
                geometry = json.loads(primitive.world_geometry_json)
                edges.append((*geometry["start"][:2], *geometry["end"][:2]))
            self.edges[scope] = edges
        return self.edges[scope]

    def _anchored_lead(self, item, pin, handle, side):
        """A lead can be drawn without having its own LOGGEN record.

        Require a separate registered lead at the *same physical terminal
        marker* and a pointer back to that marker from a different drawing.
        Neither record is attributed to the unregistered line.
        """
        b = item["pin_binding"]
        scope = pin.owner[:2]
        checks = b.get("peer_cross_checks") or []
        if (b.get("relation") != "device_internal" or b.get("component") or len(checks) != 1
                or (b.get("device") or {}).get("source") != "shared_label" or len(pin.contacts) != 1
                or b.get("native_route") or item["native_evidence"].get("pairs")
                or "TARGET_WIRE_GEOMETRY_VERIFIED" not in item["reason_codes"]):
            return None
        peer, reason = self.index.peer(pin, handle, side)
        if (reason or not peer or not peer.registered or not peer.terminal() or peer.registered.category != "装置端子"
                or len(peer.contacts) != 2 or _location(peer) != b["peer"]):
            return None
        check, = checks
        if (check["kind"] != "peer_mapping" or check["reference_port_id"] != peer.registered.record_id
                or check["local_marker"] == peer.marker or check["sheet_id"] == scope[1]
                or check["file_id"] == scope[0]):
            return None
        others = [h for h in peer.contacts if h["wire_handle"] != handle]
        if len(others) != 1:
            return None
        witness = others[0]["wire_handle"]
        witness_side = others[0]["wire_side"]
        rows = self.routes.get((*scope, witness), ())
        ends = self.index.line(scope, handle)
        other = self.index.line(scope, witness)
        if (len(rows) != 1 or not ends or not other or witness_side not in (0, 1)
                or math.dist(other[witness_side], peer.point) > EXACT or not peer.touches(witness, witness_side)):
            return None
        route, = rows
        declared = json.loads(route["ends_json"])
        ref = _parse_cross_label(route.get("lineno_raw") or "")
        if (not route.get("record_id") or not route.get("source_handle") or route.get("end_count") != 1
                or json.loads(route["wire_handles_json"]) != [witness] or len(declared) != 1
                or _registered(self.index, scope, declared[0]) is not peer or not ref
                or ref["page_no"] or ref["page_name"] or ref["handle"] != peer.owner[2]
                or ref["port_number"] != peer.number):
            return None
        # A witness can confirm only that one marker. It must not be a
        # competing path, a continuation through the symbol or a frame edge.
        registered_line, = self.index.lines[*scope, witness]
        if str(registered_line.layer).upper() != "CONNECT" and not registered_line.native_wire_style:
            return None
        drawn, = self.index.lines[*scope, handle]
        if (drawn.layer.upper() in _NON_WIRE_LAYERS or (scope[0], handle) not in self.continuous
                or (scope[0], witness) not in self.continuous):
            return "unverified_line_style"
        segment = (*ends[0], *ends[1])
        if any(_overlaps_edge(segment, edge) for edge in self._polyline_edges(scope)):
            return "competing_edge"
        for key, lines in self.index.lines.items():
            if key[:2] != scope or key[2] == handle:
                continue
            for line in lines:
                coords = line.start_x, line.start_y, line.end_x, line.end_y
                if key[2] == witness:
                    if point_segment_distance(other[1 - witness_side], segment) <= EXACT:
                        return None
                    continue
                if (any(point_segment_distance(p, segment) <= EXACT for p in _ends(coords))
                        or any(point_segment_distance(p, coords) <= EXACT for p in ends)):
                    return None
        if any((dot.file_id, dot.sheet_id) == scope and dot.validation.get("visible_planar") is True
               and point_segment_distance((dot.x, dot.y), segment) <= EXACT for dot in self.dots):
            return None
        strip = self._strip_pointer(scope, peer, check)
        if not strip:
            return "strip_pointer_unverified"
        return dict(status="verified", scope="internal_lead", peer=_location(peer), device=b["device"],
                    witness_record_id=route["record_id"], witness_handle=witness, witness_sheet=check["sheet_id"],
                    strip_pointer=strip,
                    wire_handles=[handle, witness], path=[dict(handle=handle, segment=list(segment), junction=None)],
                    departure=list(ends[side]), arrival_side=1 - side, electrical_union_eligible=False)

    def check(self, item):
        b = item.get("pin_binding") or {}
        reason = b.get("reason")
        if reason == "peer_contact_unproven":
            return self._peer_gap(item) or reason
        if reason and reason != "no_direct_peer_marker":
            return reason
        if b.get("branch_review") or (b.get("contact_role") or {}).get("reference_conflict"):
            return "conflicting_references"
        if b.get("relation") == "physical_contact":
            return "missing_peer_number"
        native = item.get("native_evidence") or {}
        pin = self.index.local(item)
        if (not pin or not item.get("in_audit_scope") or not native.get("wire_id")
                or native.get("terminal_handle") != pin.marker or native.get("port_number") not in (pin.number, None)
                or (item.get("evidence") or {}).get("competing_primitives") or len(item["wire_contacts"]) != 1):
            return "own_marker_unproven"
        scope = pin.owner[:2]
        hit, = item["wire_contacts"]
        handle, side = hit["wire_handle"], hit["wire_side"]
        if handle != native.get("wire_handle") or not pin.touches(handle, side):
            return "source_contact_unproven"
        routes = self.routes.get((*scope, handle), ())
        if not routes:
            return self._anchored_lead(item, pin, handle, side) or "missing_record"
        if len(routes) != 1:
            return "competing_wire_records"
        route, = routes
        if not route.get("record_id") or not route.get("source_handle"):
            return "missing_record"
        ends = json.loads(route["ends_json"])
        handles = json.loads(route["wire_handles_json"])
        named = [p for end in ends if (p := _registered(self.index, scope, end))]
        if b.get("relation") == "component_net" and len(ends) == route.get("end_count"):
            return self._confirmed_net(item, route, pin, named, handles)
        if len(named) != 1 or len(ends) != route.get("end_count"):
            return "record_number_mismatch"
        peer, = named
        if scope not in self.pages:
            self.pages[scope] = _Page(self.index, self.dots, scope)
        page = self.pages[scope]
        seed = page.geometry.line_id_by_handle.get(handle)
        if not seed:
            return "wire_missing_or_ambiguous"
        if len(handles) == 1:
            if not self._direct(item, route, pin, peer, ends) or b.get("peer") != _location(peer):
                return "direct_proof_missing"
            if any(other != seed for other, _ in page.neighbors(seed)):
                return "undeclared_branch"
            segments = [dict(handle=handle, segment=list(page.geometry.lines[seed]), junction=None)]
            start = list(_ends(page.geometry.lines[seed])[side])
            arrival = 1 - side
        else:
            if (reason != "no_direct_peer_marker" or len(ends) != 1 or b.get("component")
                    or not self.index.device(pin, peer)):
                return "foreign_branch"
            key = (*scope, route["record_id"], route["source_handle"])
            if key not in self.networks:
                self.networks[key] = self._trace(page, scope, route, handles, peer)
            result = self.networks[key]
            if isinstance(result, str):
                return result
            links, target, sites, arrival = result
            if sites.get(pin) != seed:
                return "source_contact_unproven"
            if seed not in links:
                return "junction_unproven"
            segments, start = page.path(links, seed, target, arrival)
        if not _consistent_pairs(item, self.pairs, route, peer):
            return "conflicting_pairs"
        return dict(status="verified", scope="component_pin" if b.get("component") else "internal_lead",
                    record_id=route["record_id"], source_handle=route["source_handle"],
                    wire_handles=handles, path=segments, departure=start, arrival_side=arrival, peer=_location(peer),
                    device=self.index.device(pin, peer), electrical_union_eligible=False)


def _matches_local_reference(link, binding, trace):
    """Check the two roles in a resolved reference without swapping their numbers."""
    peer = trace["peer"]
    other = link.get("wire_peer") or {}
    if (link.get("target_wire_contact") is not True
            or link.get("target_wire_handle") != trace["path"][0]["handle"]
            or any(other.get(k) != peer.get(k) for k in ("port_id", "insert_handle", "marker_handle", "identity"))):
        return False
    if link.get("native_resolution") == "verified_wire_peer":
        return link.get("target_identity") == peer["identity"]
    component = binding.get("component") or {}
    return bool(link.get("native_resolution") == "verified_slot" and component.get("identity")
                and link.get("target_identity") == component["identity"] == link.get("target_pin_identity")
                and link.get("target_label_handle") == component.get("label_handle")
                and link.get("target_pin_text_handle") == component.get("pin_text_handle"))


def trace_candidates(candidates, index, data, pairs, cross_page, *, primitives=()):
    evidence = LeadEvidence(index, data, pairs, primitives=primitives, cross_page=cross_page)
    pending = defaultdict(list)
    peer_pending = defaultdict(list)
    local = defaultdict(list)
    for group in ("unresolved", "candidates", "links"):
        for ref in (cross_page or {}).get(group, ()):
            site = tuple(ref.get(k) for k in ("target_file_id", "target_sheet_id", "ref_handle",
                                                "ref_port_number", "target_marker_handle"))
            if (not all(site[:4]) or not ref.get("strip_file_id") or ref["strip_file_id"] == site[0]
                    or not ref.get("strip_sheet_id") or ref["strip_sheet_id"] == site[1]):
                continue
            if group == "links":
                if site[-1] and ref.get("native_resolution") in ("verified_slot", "verified_wire_peer"):
                    local[site].append(ref)
                continue
            note = dict(sheet_id=ref["strip_sheet_id"], row=ref.get("strip_row_handle"),
                        name=ref.get("strip_identity"), reason=ref.get("status") or group)
            if site[-1]:
                pending[site].append(note)
            if ref.get("target_port_id"):
                peer_pending[(*site[:4], ref["target_port_id"])].append(note)
    for item in candidates:
        try:
            result = evidence.check(item)
            trace = dict(status="review", reason=result) if isinstance(result, str) else result
            evidence.compare(item, trace)
        except (KeyError, ValueError, TypeError, IndexError, AttributeError, ArithmeticError):
            logging.getLogger(__name__).warning("Invalid contact for %s", item.get("port_id"), exc_info=True)
            trace = dict(status="review", reason="trace_unavailable")
        b = item.get("pin_binding") or {}
        site = (item["file_id"], item["sheet_id"], item["insert_handle"], b.get("local_number"),
                b.get("marker_handle"))
        peer = trace.get("peer") or {}
        far_site = (*site[:2], peer.get("insert_handle"), peer.get("local_number"), peer.get("port_id"))
        references = [*pending.get(site, ()), *peer_pending.get(far_site, ())]
        if trace.get("status") in ("verified", "offset"):
            for link in local.get(site, ()):
                if not _matches_local_reference(link, b, trace):
                    references.append(dict(sheet_id=link["strip_sheet_id"], row=link.get("strip_row_handle"),
                                           name=link.get("strip_identity"), reason="local_reference_mismatch"))
        elif trace.get("reason") in {"missing_record", "foreign_branch", "record_number_mismatch",
                                    "direct_proof_missing", "missing_peer_number"}:
            hits = item.get("wire_contacts") or []
            if len(hits) == 1 and hits[0].get("wire_side") in (0, 1):
                ends = index.line(site[:2], hits[0].get("wire_handle"))
                if ends:
                    side = hits[0]["wire_side"]
                    trace["ray"] = [list(ends[side]), list(ends[1 - side])]
        if references:
            trace["open_references"] = references
        item["lead_trace"] = trace
