"""Physical schematic witnesses for native reciprocal branch comparisons."""

from __future__ import annotations

import json
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict, deque

from dwg_audit.audit.superworks_wire_walk import WALK_POINT_TOL, point_segment_distance
from dwg_audit.extract.superworks_semantics import PART_MARKER_GEOMETRY_TOL


def _scope(row):
    return row["file_id"], row["sheet_id"]


def _values(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _unique(rows, field):
    grouped = defaultdict(list)
    for row in rows:
        if row.get(field):
            grouped[row[field]].append(row)
    return {key: values[0] for key, values in grouped.items() if len(values) == 1}


def _segment(row):
    coords = tuple(row.get(key) for key in ("start_x", "start_y", "end_x", "end_y"))
    if all(isinstance(value, (int, float)) and math.isfinite(value) for value in coords):
        return coords
    return None


def _verified(validation):
    return (validation.get("handle_resolved") is True and validation.get("reciprocal_ok") is True
            and validation.get("stale_suspect") is False)


class _SchematicGeometry:
    def __init__(self, lines, ports, dots, *, minimum_length=WALK_POINT_TOL):
        self.ports = _unique(ports, "record_id")
        self.lines = {}
        self.line_id_by_handle = {}
        for handle, row in _unique(lines, "handle").items():
            segment = _segment(row)
            if segment is not None and math.dist(segment[:2], segment[2:]) > minimum_length:
                self.lines[row["line_id"]] = segment
                self.line_id_by_handle[handle] = row["line_id"]
        self.dots = [(row["handle"], (row["x"], row["y"])) for row in dots
                     if (_values(row.get("validation")) or {}).get("visible_planar") is not False
                     and row.get("handle") and all(isinstance(row.get(k), (int, float))
                                                  and math.isfinite(row[k]) for k in ("x", "y"))]

    def contacts(self, row):
        marker = _segment(row)
        if marker is None:
            return set()
        contacts = set()
        for hit in _values(row.get("wire_contacts")) or ():
            line = self.line_id_by_handle.get(hit.get("wire_handle"))
            side = hit.get("wire_side")
            if line is None or side not in (0, 1):
                continue
            point = self.lines[line][side * 2:side * 2 + 2]
            recorded = hit.get("x"), hit.get("y")
            if (all(isinstance(value, (int, float)) for value in recorded)
                    and math.dist(point, recorded) <= WALK_POINT_TOL
                    and point_segment_distance(point, marker) <= (row.get("tolerance") or 0)):
                contacts.add(line)
        return contacts

    def neighbors(self, *, tolerance=PART_MARKER_GEOMETRY_TOL):
        """Index a page once for repeated independent lead checks."""
        ends = sorted((point, line) for line, segment in self.lines.items()
                      for point in (segment[:2], segment[2:]))
        xs = [point[0] for point, _ in ends]
        dot_edges = defaultdict(list)
        for handle, point in self.dots:
            joined = [line for line, segment in self.lines.items()
                      if point_segment_distance(point, segment) <= tolerance]
            for line in joined:
                dot_edges[line].extend((neighbor, handle) for neighbor in joined if neighbor != line)
        def connected(current):
            neighbors = list(dot_edges.get(current, ()))
            segment = self.lines[current]
            for point in (segment[:2], segment[2:]):
                begin = bisect_left(xs, point[0] - tolerance)
                end = bisect_right(xs, point[0] + tolerance)
                neighbors.extend((line, None) for other, line in ends[begin:end]
                                 if math.dist(point, other) <= tolerance)
            return sorted(neighbors, key=lambda item: (item[0], item[1] or ""))

        return connected

    def predecessors(self, seed, *, tolerance=PART_MARKER_GEOMETRY_TOL, neighbors=None):
        """Follow coincident wire ends and explicitly marked interior junctions."""
        connected = neighbors or self.neighbors(tolerance=tolerance)
        queue = deque([seed])
        links = {seed: (None, None)}
        while queue:
            current = queue.popleft()
            for line, handle in connected(current):
                if line not in links:
                    links[line] = (current, handle)
                    queue.append(line)
        return links


def _physical_port(geometry, port_id, value, symbol, number):
    port = geometry.ports.get(port_id)
    if (port and port.get("endpoint_identity") == value and port.get("insert_handle") == symbol
            and port.get("port_number") == number and port.get("category") in {"装置端子", "端子"}
            and port.get("marker_handle") and _verified(_values(port.get("validation")) or {})
            and _segment(port) is not None):
        return port
    return None


def _route_port(geometry, end, file_id):
    ids = end.get("port_ids") or []
    if (end.get("status") == "resolved" and end.get("identity_source") == "sw_port"
            and len(ids) == 1 and end.get("file_id") == file_id):
        return _physical_port(geometry, ids[0], end.get("identity"), end.get("terminal_handle"),
                              end.get("port_number"))
    return None


def _port_location(geometry, port):
    result = {key: port.get(key) for key in ("record_id", "insert_handle", "marker_handle", "endpoint_identity",
                                             "start_x", "start_y", "end_x", "end_y")}
    result["contact_lines"] = [{"line_id": line, "start": geometry.lines[line][:2], "end": geometry.lines[line][2:]}
                               for line in sorted(geometry.contacts(port))]
    return result


def _asserted_identity(end, key):
    device, sequence = end.get("device"), end.get("seq")
    return key(f"{device}{sequence}") if device and sequence else ""


def _path(links, line):
    result = []
    while line is not None:
        previous, dot = links[line]
        result.append({"line_id": line, "junction_handle": dot})
        line = previous
    return result[::-1]


class NativeBranchNetEvidence:
    """Cross-view comparison facts reconstructed from the audit's existing findings."""

    def __init__(self, lines, ports, dots, routes, groups, *, pointers=()):
        self.pointers = pointers
        self._lines = defaultdict(list)
        self._component_lines = defaultdict(list)
        self._ports = defaultdict(list)
        self._dots = defaultdict(list)
        self._routes = defaultdict(list)
        self._geometry = {}
        self._groups = {(group.file_id, group.sheet_id, group.line_group_id): group.member_line_ids
                        for group in groups}
        for row in lines:
            if row.get("dxf_visible") is not True or row.get("source_block_name"):
                continue
            connect = str(row.get("layer") or "").upper() == "CONNECT"
            if connect:
                self._lines[_scope(row)].append(row)
            if row.get("source_entity_type") == "LINE" and (connect or row.get("native_wire_style")):
                self._component_lines[_scope(row)].append(row)
        for source, target in ((ports, self._ports), (dots, self._dots), (routes, self._routes)):
            for row in source:
                target[_scope(row)].append(row)

    def component_routes(self):
        from dwg_audit.audit.native_component_nets import current_trace
        geometries = {}
        for rows in self._routes.values():
            for row in rows:
                proof = _values(row.get("component_net_json"))
                scope = _scope(row)
                if (not isinstance(proof, dict) or proof.get("record_id") != row.get("record_id")
                        or proof.get("source_handle") != row.get("source_handle")
                        or (proof.get("file_id"), proof.get("sheet_id")) != scope
                        or not proof.get("declared_sites")):
                    continue
                if scope not in geometries:
                    dots = [d for d in self._dots[scope] if (_values(d.get("validation")) or {}).get("visible_planar")]
                    geometries[scope] = _SchematicGeometry(self._component_lines[scope], self._ports[scope], dots)
                if not proof.get("reason") and not current_trace(geometries[scope], proof, row):
                    proof = dict(proof, reason="branch_facts_changed")
                yield proof

    def _sheet(self, pair):
        key = pair.file_id, pair.sheet_id
        if key not in self._geometry:
            self._geometry[key] = _SchematicGeometry(self._lines[key], self._ports[key], self._dots[key])
        return self._geometry[key]

    def _wire(self, pair):
        evidence = pair.evidence or {}
        native = evidence.get("superworks") or {}
        view = evidence.get("view_scope") or {}
        if (pair.pair_kind != "wire_component_mapping" or pair.status != "pass" or pair.confidence < .95
                or evidence.get("source") != "superworks" or native.get("source") != "superworks"
                or evidence.get("recognition_state") not in (None, "RESOLVED") or evidence.get("sw_conflicts")
                or view.get("view") != "schematic" or view.get("file_id") != pair.file_id
                or view.get("sheet_id") != pair.sheet_id):
            return None
        geometry = self._sheet(pair)
        member_lines = set(self._groups.get((pair.file_id, pair.sheet_id, pair.line_group_id), ()))
        ports = []
        for side in ("left", "right"):
            end = native.get(side) or {}
            value = getattr(pair, f"{side}_value")
            port_ids = end.get("port_ids") or []
            if (end.get("value") != value or end.get("candidate_values") != [value] or len(port_ids) != 1
                    or end.get("competing_ports") or end.get("wire_touched") is not True
                    or not _verified(end.get("validation") or {})):
                return None
            port = _physical_port(geometry, port_ids[0], value, end.get("symbol_handle"), end.get("port_number"))
            if port is None:
                return None
            ports.append(port)
            member_lines.intersection_update(geometry.contacts(port))
        if len(member_lines) == 1 and ports[0] != ports[1]:
            return ports, next(iter(member_lines))
        return None

    def _range_route(self, pair, shared, members, key):
        bound = self._wire(pair)
        if bound is None:
            return None
        ports, line = bound
        named = next(port for port in ports if key(port["endpoint_identity"]) != shared)
        geometry = self._sheet(pair)
        declared = None
        for route in self._routes[(pair.file_id, pair.sheet_id)]:
            if (not route.get("record_id") or not route.get("source_handle")
                    or geometry.line_id_by_handle.get(route.get("wire_handle")) != line):
                continue
            assertions = defaultdict(list)
            for end in _values(route.get("ends_json")) or ():
                port = _route_port(geometry, end, pair.file_id)
                assertions[port["record_id"] if port else None].append(_asserted_identity(end, key))
            match = (set(assertions) == {port["record_id"] for port in ports}
                     and len(assertions[named["record_id"]]) == len(members)
                     and set(assertions[named["record_id"]]) == members
                     and all(key(port["endpoint_identity"]) != shared or assertions[port["record_id"]] == [shared]
                             for port in ports))
            result = {"reason": None if match else "drawn_range_members_mismatch", "pair_id": pair.pair_id,
                      "record_id": route["record_id"], "source_handle": route["source_handle"],
                      "file_id": pair.file_id, "sheet_id": pair.sheet_id, "line_id": line,
                      "printed_members": sorted(members), "record_members": assertions[named["record_id"]],
                      "problem_ports": [] if match else [_port_location(geometry, named)]}
            if not match:
                return result
            declared = result
        return declared

    def compare(self, pair, expected, pairs, *, key, range_members):
        """Return a trace and optional failure for this pair's multi-end route."""
        local_routes = self._routes[(pair.file_id, pair.sheet_id)]
        shared, extra = key(pair.left_value), key(pair.right_value)
        members = {key(value) for value in range_members(pair.right_value)}
        if members & expected:
            return self._range_route(pair, shared, members, key)
        bound = self._wire(pair) if local_routes else None
        if bound is None:
            return None
        geometry = self._sheet(pair)
        ports, seed = bound
        bound_ids = {port["record_id"] for port in ports}
        result = failure = None
        links = None
        drawn = None
        for route in local_routes:
            if route.get("source_kind") != "LOGGEN" or not route.get("source_handle") or not route.get("record_id"):
                continue
            ends = _values(route.get("ends_json")) or []
            if len(ends) < 3 or not bound_ids <= {port_id for end in ends for port_id in (end.get("port_ids") or ())}:
                continue
            record_ports = []
            unresolved = []
            incompatible = []
            declared_destinations = {}
            for end in ends:
                port = _route_port(geometry, end, pair.file_id)
                if port is None:
                    unresolved.append(end)
                else:
                    record_ports.append(port)
                    declared = _asserted_identity(end, key)
                    declared_destinations[port["record_id"]] = declared
                    if declared != key(port["endpoint_identity"]):
                        incompatible.append(port)
            identities = {key(port["endpoint_identity"]) for port in record_ports}
            if links is None:
                links = geometry.predecessors(seed)
                drawn = {port["record_id"]: port for port in geometry.ports.values()
                         if port.get("endpoint_identity") and _physical_port(
                             geometry, port["record_id"], port["endpoint_identity"], port.get("insert_handle"),
                             port.get("port_number")) and geometry.contacts(port) & links.keys()}
            paths = {}
            for port in record_ports:
                reached = geometry.contacts(port) & links.keys()
                if reached:
                    paths[port["record_id"]] = _path(links, min(reached))

            native_covered = identities & expected
            covered = set(native_covered)
            range_routes = []
            range_failure = None
            for other in pairs if covered != expected else ():
                if key(other.right_value) == shared:
                    named = other.left_value
                elif key(other.left_value) == shared:
                    named = other.right_value
                else:
                    continue
                members = {key(value) for value in range_members(named)}
                if extra in members and (members & expected) - native_covered:
                    support = self._range_route(other, shared, members, key)
                    if support is None:
                        continue
                    if support["reason"] is None:
                        covered.update(members & expected)
                        range_routes.append(support)
                    else:
                        range_failure = support

            unexpected = identities - expected - {shared, extra}
            problem_ports = [port for port in record_ports if port["record_id"] not in paths
                             or key(port["endpoint_identity"]) in unexpected]
            undeclared = drawn.keys() - paths.keys()
            reason = None
            if unresolved or len(identities) != len(record_ports) or "" in identities:
                reason = "drawn_port_identity_unverified"
                for end in unresolved:
                    candidates = [port for port in geometry.ports.values() if
                                  port.get("insert_handle") == end.get("terminal_handle") and
                                  port.get("port_number") == end.get("port_number") and _segment(port) is not None]
                    if len(candidates) == 1:
                        problem_ports.extend(candidates)
            elif len(paths) < len(record_ports):
                reason = "drawn_ports_disconnected"
            elif incompatible or unexpected or undeclared or (covered != expected and range_failure is None):
                reason = "drawn_destinations_mismatch"
                problem_ports.extend(port for port in incompatible if port not in problem_ports)
                problem_ports.extend(drawn[port_id] for port_id in sorted(undeclared))
            result = {"reason": reason, "pair_id": pair.pair_id, "file_id": pair.file_id, "sheet_id": pair.sheet_id,
                      "record_id": route.get("record_id"), "source_handle": route["source_handle"], "paths": paths,
                      "range_routes": range_routes, "uncovered_destinations": sorted(expected - covered),
                      "declared_destinations": declared_destinations,
                      "problem_ports": [_port_location(geometry, port)
                                        for port in (problem_ports or (ports if reason else []))]}
            if reason is not None:
                failure = result
            elif range_failure is not None:
                failure = range_failure
        return failure or result
