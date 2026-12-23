"""Read-only coverage of scoped CAD ports, source wires and observed wire groups."""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass

from dwg_audit.audit.coverage import _line_in_conductive_wire_scope, _sheet_contexts
from dwg_audit.audit.terminal_identity import audit_endpoint_value, backplate_identity, global_identity_eligible


@dataclass(slots=True)
class PhysicalCoverage:
    ports: list[dict]
    wires: list[dict]
    networks: list[dict]
    summary: dict


_TOLERANCE = 0.25
_RESERVED = frozenset({"spare", "reserved", "unused", "备用", "预留", "空端子", "未使用"})
_CONDUCTIVE_PAIR_KINDS = frozenset({"ordinary_pair", "wire_component_mapping"})


def _id(kind, *parts):
    digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return f"{kind}-{digest[:24]}"


def _point(x, y):
    if isinstance(x, (float, int)) and isinstance(y, (float, int)) and math.isfinite(x) and math.isfinite(y):
        return [x, y]
    return None


def _line_points(line):
    return ([line.start_x, line.start_y], [line.end_x, line.end_y])


def _scope(item):
    return item.file_id, item.sheet_id


def _port_scope(port):
    return port["file_id"], port["sheet_id"]


def _group_key(item):
    return (*_scope(item), item.line_group_id)


def _in_scope(point, context):
    if context.get("audit_disposition") in {"skip_stable", "classify_only"} or context.get("audit_role") == "skip":
        return False
    bbox = context.get("audit_area_bbox")
    return not bbox or (point is not None and bbox[0] <= point[0] <= bbox[2] and bbox[1] <= point[1] <= bbox[3])


def _relation_class(pair):
    evidence = pair.evidence
    if pair.status == "discard":
        return "audit_only" if evidence.get("discard_reason") == "device_internal" else "discarded"
    if evidence.get("component_port_label_only"):
        return "audit_only"
    if evidence.get("ordinary_pair_shadow_only"):
        return "audit_only"
    if pair.pair_kind == "ordinary_pair" and evidence.get("ordinary_pair_eligible") is False:
        return "discarded"
    if not global_identity_eligible(pair):
        if pair.status == "pass" or evidence.get("local_relation_state") == "RESOLVED":
            return "local_only"
    return "project_relation" if pair.status == "pass" else "review_only"


def _register(ports, scope, owner, marker, source, *, coords=(), identity=None, insert_handle=None,
              contact=(), aliases=(), reasons=(), definition=None, witness=None):
    if not owner or not marker:
        return None
    key = (*scope, str(owner).strip("/"), str(marker))
    if key not in ports:
        ports[key] = {
            "port_id": _id("port", *key), "file_id": scope[0], "sheet_id": scope[1],
            "instance_path": key[2], "marker_handle": str(marker), "insert_handle": insert_handle,
            "coordinates": [], "endpoint_aliases": [], "definition": definition, "sources": [], "producer_ids": [],
            "wire_contacts": [], "relations": [], "observation_ids": [], "reason_codes": [], "evidence": [],
            "canonical_endpoint_observations": [],
        }
    row = ports[key]
    for value, field in ((source, "sources"), (identity, "endpoint_aliases")):
        if value and value not in row[field]:
            row[field].append(value)
    for values, field in ((coords, "coordinates"), (contact, "wire_contacts"),
                          (aliases, "producer_ids"), (reasons, "reason_codes")):
        row[field].extend(value for value in values if value and value not in row[field])
    if witness and witness not in row["evidence"]:
        row["evidence"].append(witness)
    return row


def _geometry_contacts(scope, point, grid, *, direction=None):
    if point is None:
        return []
    i, j = (math.floor(value / _TOLERANCE) for value in point)
    result = []
    for di in (-1, 0, 1):
        for dj in (-1, 0, 1):
            for line, side, end, other in grid.get((*scope, i + di, j + dj), ()):
                distance = math.dist(point, end)
                if distance > _TOLERANCE:
                    continue
                if direction:
                    length = math.dist(end, other)
                    if not length or sum(direction[k] * (other[k] - end[k]) for k in (0, 1)) / length < 0.98:
                        continue
                result.append({"wire_handle": line.handle, "wire_side": side, "x": end[0], "y": end[1],
                               "line_id": line.line_id, "residual": distance})
    return result


def _port_contact_lines(port, by_handle):
    ids = set()
    for contact in port["wire_contacts"]:
        candidates = by_handle.get((*_port_scope(port), contact.get("wire_handle")), ())
        side, point = contact.get("wire_side"), _point(contact.get("x"), contact.get("y"))
        if point:
            candidates = [line for line in candidates if min(math.dist(end, point) for end in _line_points(line)) <= _TOLERANCE]
            if side in (0, 1):
                candidates = [line for line in candidates if line.source_entity_type.upper() != "LINE"
                              or math.dist(_line_points(line)[side], point) <= _TOLERANCE]
        candidates = [line for line in candidates if not contact.get("line_id") or contact["line_id"] == line.line_id]
        if len(candidates) == 1:
            [line] = candidates
            contact["line_id"] = line.line_id
            ids.add(line.line_id)
    return ids


def _native_ports(artifacts, ports, grid):
    data = artifacts.superworks
    definitions = {symbol.record_id: symbol.block_name for symbol in getattr(data, "symbols", ())}
    definitions.update({part.record_id: part.block_name for part in getattr(data, "part_instances", ())})
    native = [
        {name: getattr(port, name) for name in (
            "file_id", "sheet_id", "instance_path", "marker_handle", "insert_handle", "record_id", "symbol_id", "label", "pin",
            "validation", "start_x", "start_y", "end_x", "end_y", "endpoint_identity",
            "category", "wire_contacts", "reason_codes", "port_number",
        )} for port in getattr(data, "ports", ())
    ]
    native.extend(port for part in getattr(data, "part_instances", ()) for port in part.ports)
    for port in native:
        owner = (port.get("validation") or {}).get("definition_path") or port.get("instance_path")
        label, pin = port.get("label") or {}, port.get("pin") or {}
        witness = {"native_port_id": port["record_id"], "port_number": port.get("port_number"),
                   "category": port.get("category"), "label_handle": label.get("handle"), "pin_handle": pin.get("handle")}
        own_insert = str(owner).rsplit("/", 1)[-1] if owner else None
        row = _register(ports, _port_scope(port), owner, port.get("marker_handle"), "superworks",
                  coords=[_point(port.get("start_x"), port.get("start_y")), _point(port.get("end_x"), port.get("end_y"))],
                  identity=port.get("endpoint_identity"), aliases=[port["record_id"]],
                  contact=[dict(item) for item in port.get("wire_contacts", ())], reasons=port.get("reason_codes", ()),
                  definition=definitions.get(port.get("symbol_id")), witness=witness, insert_handle=own_insert)
        reserve = str(port.get("port_number") or "").strip().casefold() in _RESERVED
        reserve |= bool(pin.get("resolved") and str(pin.get("normalized") or "").strip().casefold() in _RESERVED)
        if row and reserve:
            row["explicit_reserve"] = True

    for strip in getattr(data, "strip_rows", ()):
        for connection in strip.connections:
            handle = connection.get("handle")
            if not handle:
                continue
            row = _register(ports, _scope(strip), strip.row_handle, handle, "superworks_strip_cell",
                            coords=[_point(connection.get("x"), connection.get("y"))],
                            identity=strip.endpoint_identity, reasons=strip.reason_codes,
                            witness={"strip_record_id": strip.record_id, "header_handle": strip.header.get("handle"),
                                     "side": connection.get("side"), "branch": connection.get("branch")})
            if (row and connection.get("reciprocal_ok") is True
                    and str(connection.get("normalized") or "").strip().casefold() in _RESERVED):
                row["explicit_reserve"] = True

    for binding in artifacts.terminal_port_bindings:
        scope, point = _scope(binding), _point(binding.port_x, binding.port_y)
        _register(ports, scope, binding.insert_handle, binding.definition_line_handle, "terminal_xrecord",
                  coords=[point], identity=binding.text_value, definition=binding.definition_name,
                  contact=_geometry_contacts(scope, point, grid), insert_handle=binding.insert_handle,
                  witness={"text_handle": binding.text_handle, "xrecord_handle": binding.xrecord_handle,
                           "xrecord_owner_handle": binding.xrecord_owner_handle,
                           "connect_line_handle": binding.connect_line_handle})

    for text in artifacts.texts:
        for port in json.loads(text.physical_ports_json or "[]"):
            point = port["position"]
            _register(ports, _scope(text), port["insert_handle"], port["port_id"], "labelled_terminal_geometry",
                      coords=[point], identity=text.normalized_text, definition=text.source_block_name,
                      contact=_geometry_contacts(_scope(text), point, grid, direction=port["outward_direction"]),
                      insert_handle=port["insert_handle"],
                      witness={"text_handle": text.handle, "family_rule": port["family_rule"]})


def _pair_ports(pair, ports, grid, aliases):
    """Associate the exact physical endpoints claimed by the relation."""
    evidence, scope = pair.evidence, _scope(pair)
    sw, path = evidence.get("superworks") or {}, evidence.get("wire_path") or {}
    for side, path_name in (("left", "start_contact"), ("right", "end_contact")):
        endpoint = sw.get(side) or {}
        value = getattr(pair, f"{side}_value")
        ids = endpoint.get("port_ids") or ()
        # A partial annotation whose fixed endpoint disagrees does not consume the physical port.
        if endpoint.get("value") and str(value or "").casefold() != str(endpoint["value"]).casefold():
            ids = ()
        if side == "left" and sw.get("port_id"):
            ids = [*ids, sw["port_id"]]
        for native_id in ids:
            row = aliases.get(native_id)
            if row and _port_scope(row) == scope:
                yield side, row, endpoint.get("wire_touched") is not False

        selected = evidence.get(f"selected_{side}_physical_endpoint") or {}
        selected_key = (*scope, selected.get("insert_handle"), selected.get("port_id"))
        if selected_key in ports:
            yield side, ports[selected_key], True

        if side == "left" and sw.get("row_id"):
            cell = ports.get((*scope, sw.get("row_handle"), sw.get("connection_handle")))
            if cell:
                yield side, cell, True

        contact = path.get(path_name) or {}
        key = contact.get("physical_key") or ()
        if len(key) == 4 and tuple(key[:2]) == scope:
            coords = _point(getattr(pair, f"{side}_coord_x"), getattr(pair, f"{side}_coord_y"))
            segments = path.get("segments") or []
            line_id = (segments[0 if side == "left" else -1]).get("line_id") if segments else None
            hits = _geometry_contacts(scope, coords, grid)
            row = _register(ports, scope, key[2], key[3], evidence.get("source", "drawn_path"),
                            identity=value, coords=[coords], contact=[hit for hit in hits if hit["line_id"] == line_id],
                            witness={k: contact[k] for k in ("pin_text_handle", "circle_handle", "designator_handle",
                                                            "lead_handle", "blade_handle", "role") if k in contact})
            if row:
                yield side, row, True

        backplate = backplate_identity(pair) if side == "left" else None
        if backplate and backplate["local_relation_verified"]:
            key = backplate["physical_key"]
            row = _register(ports, scope, key[2], key[3], "backplate_table",
                            coords=[_point(pair.left_coord_x, pair.left_coord_y)],
                            identity=backplate["display_alias"], reasons=backplate["missing_fields"],
                            witness={"source_pair_id": pair.pair_id, "physical_key": key})
            if row:
                yield side, row, True


def _attach_audit_evidence(ports_by_alias, observations, routes, cross_page, device_internal):
    for observation in observations:
        for side in ("left", "right"):
            for original_id in (observation.get(side) or {}).get("port_ids") or ():
                row = ports_by_alias.get(original_id)
                if row:
                    row["observation_ids"].append(observation["record_id"])
                    row["reason_codes"].extend(observation.get("reason_codes", ()))
    for original_id, link_ids in (cross_page or {}).get("covered", {}).items():
        row = ports_by_alias.get(original_id)
        if row:
            row["relations"].extend({"class": "audit_only", "kind": "cross_page_continuity", "id": value}
                                    for value in link_ids)
    for link in (device_internal or {}).get("links", ()):
        for original_id in (link.get("port_id"), link.get("element_port_id")):
            row = ports_by_alias.get(original_id)
            if row:
                row["relations"].append({"class": "audit_only", "kind": "device_internal", "id": link["link_id"]})
    for route in routes:
        for end in json.loads(route.get("ends_json") or "[]"):
            for original_id in end.get("port_ids") or ():
                row = ports_by_alias.get(original_id)
                if row:
                    row["observation_ids"].append(route["record_id"])
                    if route.get("admission_status") == "not_admitted" and route.get("admission_reason"):
                        row["reason_codes"].append(route["admission_reason"])


def _merge_port_views(ports):
    """Coalesce a native/geometry alias only for reciprocal unique owner and source-end matches."""
    claims = defaultdict(list)
    for port in ports.values():
        for contact in port["wire_contacts"]:
            if contact.get("line_id") and contact.get("wire_side") in (0, 1):
                claims[(*_port_scope(port), port["instance_path"], contact["line_id"], contact["wire_side"])].append(port)
    matches = defaultdict(set)
    by_id = {port["port_id"]: port for port in ports.values()}
    for claims_at_end in claims.values():
        natives = {port["port_id"] for port in claims_at_end if "superworks" in port["sources"]}
        contact_views = {port["port_id"] for port in claims_at_end if "superworks" not in port["sources"]}
        for native in natives:
            matches[native].update(contact_views)
        for view in contact_views:
            matches[view].update(natives)
    aliases = {}
    for native, targets in matches.items():
        if len(targets) != 1 or "superworks" not in by_id[native]["sources"]:
            continue
        [view] = targets
        if matches[view] != {native}:
            continue
        aliases[view] = native
        main, duplicate = by_id[native], by_id[view]
        main["evidence"].append({"physical_alias_id": view, "marker_handle": duplicate["marker_handle"]})
        for field in ("coordinates", "endpoint_aliases", "sources", "producer_ids", "wire_contacts",
                      "relations", "observation_ids", "reason_codes", "evidence", "candidate_refs",
                      "canonical_endpoint_observations"):
            values = duplicate.get(field)
            if values:
                combined = main.setdefault(field, [])
                combined.extend(value for value in values if value not in combined)
    return aliases


def _classification(classes, *, connected, explicit_reserve=False):
    for status in ("project_relation", "local_only", "audit_only", "review_only"):
        if status in classes:
            return status
    if connected:
        return "connected_unresolved"
    if explicit_reserve:
        return "explicit_reserve"
    return "unknown"


def _proven_internal(link):
    # The SW device-internal builder has already checked both endpoints and
    # their categories. Legacy link IDs alone do not prove common ownership.
    label = link.get("device_label")
    return (link.get("relation") == "device_internal" and link.get("overruled_by_pair") is False
            and link.get("port_id") and link.get("endpoint_identity") and label
            and label.casefold() == (link.get("element_label") or "").casefold())


def _summary(rows, *, port, internal_ids=()):
    counts = Counter(row["coverage_status"] for row in rows)
    observed = "contact_observed" if port else "wire_evidence"
    eligible = [row for row in rows if row.get(observed) and row["in_audit_scope"]
                and row["coverage_status"] != "candidate"]
    internal = [row for row in eligible if row["coverage_status"] == "audit_only"
                and any(r.get("kind") == "device_internal" and r["id"] in internal_ids for r in row["relations"])]
    excluded = {id(row) for row in internal}
    eligible = [row for row in eligible if id(row) not in excluded]
    covered = sum(row["coverage_status"] == "project_relation" for row in eligible)
    reason_codes = Counter(reason for row in rows if row["coverage_status"] in {"connected_unresolved", "review_only"}
                           for reason in row["reason_codes"])
    return {"observations": len(rows), "excluded_internal": len(excluded), "eligible_observed": len(eligible), "project_relations": covered,
            "project_relation_fraction": covered / len(eligible) if eligible else None,
            "status_counts": dict(sorted(counts.items())), "unresolved_reason_counts": dict(sorted(reason_codes.items()))}


def annotate_candidate_evidence(candidates, wires, primitives, unregistered, links):
    """Attach independent observations without upgrading a slot to an electrical endpoint."""
    from dwg_audit.audit.project_symbol_discovery import CONTACT_TOL

    if not candidates:
        return
    owners = {(*_port_scope(c), c["instance_path"]) for c in candidates}
    centers, pins, segments, internal = (defaultdict(list) for _ in range(4))
    for row in primitives:
        key = (*_scope(row), row.nested_path)
        if key not in owners or row.source_entity_type != "LWPOLYLINE" or row.primitive_kind != "ARC":
            continue
        center = json.loads(row.world_geometry_json).get("center")
        if center:
            centers[key].append((center[:2], row.entity_handle))
    for block in unregistered:
        key = (*_port_scope(block), block["insert_handle"])
        points = block["termpoints"]
        for point in json.loads(points) if isinstance(points, str) else points:
            mid = [(a + b) / 2 for a, b in zip(point["a"], point["b"])]
            pins[key].append((mid, point["number"]))
    for wire in wires:
        segments[(*_port_scope(wire), wire["handle"])].append(wire)
    for link in links:
        internal[(*_port_scope(link), link.get("element_insert_handle"), link.get("element_port_number"),
                  link.get("wire_handle"))].append(link)
    for c in candidates:
        point = c["coordinates"][0]
        scope = _port_scope(c)
        owner = (*scope, c["insert_handle"])
        markers = {handle for mid, handle in centers[(*scope, c["instance_path"])]
                   if math.dist(mid, point) <= CONTACT_TOL}
        numbers = [number for mid, number in pins[owner] if math.dist(mid, point) <= CONTACT_TOL]
        number = numbers[0] if len(numbers) == 1 else None
        handle = c["wire_contacts"][0]["wire_handle"] if len(c["wire_contacts"]) == 1 else None
        matches = [w for w in segments[(*scope, handle)] if any(
            math.dist(p, point) <= CONTACT_TOL for p in w["coordinates"])]
        wire = matches[0] if len(matches) == 1 else {}
        c["native_evidence"] = {
            "terminal_handle": next(iter(markers)) if len(markers) == 1 else None,
            "marker_observed": len(markers) == 1 or len(numbers) == 1,
            "port_number": number, "wire_handle": handle, "wire_id": wire.get("wire_id"),
            "pairs": [{"id": r["id"], "status": r["status"]} for r in wire.get("relations", ())
                      if r.get("status") and r["status"] != "discard"],
            "internal_links": [],
        }
        links_here = internal[(*owner, number, handle)] if number and handle and wire else []
        c["native_evidence"]["internal_links"] = [link["link_id"] for link in links_here]
        if len(links_here) == 1 and _proven_internal(links_here[0]):
            c["native_evidence"]["internal_proof"] = {
                key: links_here[0][key] for key in ("link_id", "port_id", "device_label", "endpoint_identity")
            }


def build_physical_coverage(artifacts, *, config=None, page_classifications=None, cross_page=None,
                            device_internal=None) -> PhysicalCoverage:
    project_id = artifacts.scan.manifest.project_id
    contexts = _sheet_contexts(artifacts.scan.pages, page_classifications)
    lines = {line.line_id: line for line in artifacts.lines}
    groups = {_group_key(group): group for group in artifacts.line_groups}
    by_handle, grid = defaultdict(list), defaultdict(list)
    for line in artifacts.lines:
        if line.source_block_name or line.dxf_visible is False:
            continue
        scope = _scope(line)
        by_handle[(*scope, line.handle)].append(line)
        if line.source_entity_type.upper() != "LINE":
            continue
        points = _line_points(line)
        for side, point in enumerate(points):
            if all(math.isfinite(value) for value in point):
                cell = tuple(math.floor(value / _TOLERANCE) for value in point)
                grid[(*scope, *cell)].append((line, side, point, points[1 - side]))

    ports = {}
    _native_ports(artifacts, ports, grid)
    aliases = {alias: port for port in ports.values() for alias in port["producer_ids"]}
    for candidate in artifacts.terminal_candidates:
        physical = candidate.physical_endpoint_evidence
        if not physical:
            continue
        port = ports.get((*_scope(candidate), physical.get("insert_handle"), physical.get("port_id")))
        if port:
            port.setdefault("candidate_refs", []).append({
                "candidate_id": candidate.candidate_id, "text_id": candidate.text_id,
                "status": candidate.status, "value": candidate.value, "line_group_id": candidate.line_group_id,
                "reason": candidate.rejection_reason,
            })
    sw = artifacts.superworks
    observations, routes = getattr(sw, "resolution_observations", ()), getattr(sw, "wire_route_rows", ())
    _attach_audit_evidence(aliases, observations, routes, cross_page, device_internal)

    wire_relations, network_relations, network_ports = defaultdict(list), defaultdict(list), defaultdict(set)
    for pair in artifacts.pairs:
        key = _group_key(pair)
        classification = _relation_class(pair)
        relation = {"id": pair.pair_id, "kind": pair.pair_kind, "class": classification, "status": pair.status}
        for side, port, has_physical_witness in _pair_ports(pair, ports, grid, aliases):
            if has_physical_witness:
                port["relations"].append({**relation, "side": side})
                network_ports[key].add(port["port_id"])
            else:
                port.setdefault("unverified_pair_refs", []).append(pair.pair_id)
                port["reason_codes"].append("pair_physical_port_contact_unverified")
            if classification == "project_relation" and has_physical_witness:
                canonical = audit_endpoint_value(pair, side)
                if canonical:
                    port["canonical_endpoint_observations"].append({"value": canonical, "pair_id": pair.pair_id})

        evidence = pair.evidence
        members = set(evidence.get("supporting_line_ids") or ())
        group = groups.get(key)
        if group and pair.pair_kind in _CONDUCTIVE_PAIR_KINDS and not evidence.get("component_port_label_only"):
            members.update(group.member_line_ids)
            network_relations[key].append(relation)
        for line_id in members:
            if line_id in lines and _scope(lines[line_id]) == _scope(pair):
                wire_relations[line_id].append(relation)

        multi = evidence.get("authoritative_multi_endpoint_terminal_network") or {}
        if group and multi.get("membership_complete") is True:
            network_relations[key].append({"id": pair.pair_id, "kind": "measured_multi_endpoint", "class": "audit_only"})
            for member in multi.get("ports", ()):
                port = ports.get((*_scope(pair), member.get("insert_handle"), member.get("definition_line_handle")))
                if port:
                    port["relations"].append({"id": pair.pair_id, "kind": "measured_multi_endpoint", "class": "audit_only"})
                    network_ports[key].add(port["port_id"])
    for link in (device_internal or {}).get("links", ()):
        for handle in {*link.get("wire_handles", ()), link.get("wire_handle")}:
            for line in by_handle.get((link.get("file_id"), link.get("sheet_id"), handle), ()):
                wire_relations[line.line_id].append({"id": link["link_id"], "kind": "device_internal", "class": "audit_only"})

    wire_ports, group_membership, wire_evidence = defaultdict(set), defaultdict(set), defaultdict(list)
    for key, group in groups.items():
        for line_id in group.member_line_ids:
            if line_id in lines and _scope(lines[line_id]) == key[:2]:
                group_membership[line_id].add(group.line_group_id)
    for item in [*observations, *routes]:
        handles = item.get("source_handles") or [item.get("wire_handle")]
        for handle in handles:
            for line in by_handle.get((item.get("file_id"), item.get("sheet_id"), handle), ()):
                wire_evidence[line.line_id].append({"id": item["record_id"],
                    "state": item.get("state") or item.get("admission_status"),
                    "reasons": item.get("reason_codes") or ([item["admission_reason"]] if item.get("admission_reason") else [])})

    for port in ports.values():
        _port_contact_lines(port, by_handle)
    for link in (cross_page or {}).get("links", ()):
        if not link.get("covers_target"):
            continue
        target = aliases.get(link.get("target_port_id"))
        if not target:
            continue
        matches = {contact["line_id"] for contact in target["wire_contacts"] if contact.get("line_id")
                   and (not link.get("target_wire_handle") or contact.get("wire_handle") == link["target_wire_handle"])}
        if len(matches) == 1:
            [line_id] = matches
            wire_relations[line_id].append({"id": link["link_id"], "kind": "cross_page_continuity", "class": "audit_only"})
    merged_aliases = _merge_port_views(ports)
    for key, port_ids in network_ports.items():
        network_ports[key] = {merged_aliases.get(port_id, port_id) for port_id in port_ids}
    physical_ports = [port for port in ports.values() if port["port_id"] not in merged_aliases]
    for port in physical_ports:
        contact_ids = _port_contact_lines(port, by_handle)
        for line_id in contact_ids:
            wire_ports[line_id].add(port["port_id"])
            for group_id in group_membership[line_id]:
                network_ports[(*_port_scope(port), group_id)].add(port["port_id"])
        port["contact_observed"] = bool(contact_ids)
        port["in_audit_scope"] = any(_in_scope(p, contexts.get(port["sheet_id"], {})) for p in port["coordinates"])
        port["coverage_status"] = _classification({r["class"] for r in port["relations"]}, connected=bool(contact_ids),
                                                   explicit_reserve=port.pop("explicit_reserve", False))
        if port["coverage_status"] == "connected_unresolved":
            port["reason_codes"].append("no_production_relation_for_contact")
        if port["coverage_status"] == "unknown":
            port["reason_codes"].append("wire_contact_source_missing" if port["wire_contacts"] else "no_verified_wire_contact")
        port["reason_codes"] = sorted(set(port["reason_codes"]))
        port["observation_ids"] = sorted(set(port["observation_ids"]))

    wires, wire_ids = [], {}
    for line_id, line in lines.items():
        scope = _scope(line)
        context = contexts.get(line.sheet_id, {})
        relations, evidence = wire_relations[line_id], wire_evidence[line_id]
        physical_witness = bool(wire_ports[line_id] or any(r["class"] != "discarded" for r in relations))
        in_scope = _line_in_conductive_wire_scope(
            line, context, is_line_group_member=physical_witness or bool(group_membership[line_id]),
        )
        observed = physical_witness or bool(line.native_wire_style)
        if not observed and (not in_scope or line.dxf_visible is False or line.source_block_name):
            continue
        coords = _line_points(line)
        wire_id = _id("wire", *scope, line.handle, sorted(coords))
        wire_ids[line_id] = wire_id
        status = _classification({r["class"] for r in relations}, connected=observed)
        reasons = {reason for record in evidence for reason in record["reasons"]}
        if status == "connected_unresolved":
            reasons.add("no_production_relation_for_wire")
        if status == "unknown":
            reasons.add("line_group_only" if group_membership[line_id] else "wire_geometry_unconfirmed")
        wires.append({"wire_id": wire_id, "file_id": scope[0], "sheet_id": scope[1], "handle": line.handle,
                      "line_id": line_id, "coordinates": coords, "layer": line.layer,
                      "wire_style": line.native_wire_style, "in_audit_scope": in_scope and context.get("audit_role") != "skip",
                      "wire_evidence": observed, "coverage_status": status, "port_ids": sorted(wire_ports[line_id]),
                      "line_group_ids": sorted(group_membership[line_id]), "relations": relations,
                      "observations": evidence, "reason_codes": sorted(reasons)})

    networks = {}
    for key, group in groups.items():
        member_ids = sorted({wire_ids[line_id] for line_id in group.member_line_ids if line_id in wire_ids})
        if member_ids:
            coords = sorted(([group.start_x, group.start_y], [group.end_x, group.end_y]))
            identity = _id("group", *key[:2], member_ids, coords)
            network = networks.setdefault(identity, {"network_id": identity, "file_id": key[0], "sheet_id": key[1],
                "line_group_ids": [], "topology_kind": "observed_line_group", "coordinates": coords,
                "wire_ids": member_ids, "port_ids": [], "relations": [], "electrical_union_eligible": False})
            network["line_group_ids"].append(group.line_group_id)
            network["port_ids"] = sorted(set(network["port_ids"]) | network_ports[key])
            network["relations"].extend(r for r in network_relations[key] if r not in network["relations"])

    wire_statuses = {wire["line_id"]: wire["coverage_status"] for wire in wires}
    for port in physical_ports:
        for contact in port["wire_contacts"]:
            if contact.get("line_id") in wire_statuses:
                contact["wire_id"] = wire_ids[contact["line_id"]]
                contact["wire_coverage_status"] = wire_statuses[contact["line_id"]]
    if config is not None:
        from dwg_audit.audit.project_symbol_discovery import discover_project_symbol_ports
        pages = [page for page in artifacts.scan.pages
                 if page.audit_area_bbox and _in_scope(page.audit_area_bbox[:2], contexts.get(page.sheet_id, {}))]
        for candidate in discover_project_symbol_ports(project_id, pages, artifacts.primitive_segments,
                                                       known_ports=physical_ports, config=config):
            candidate["port_id"] = _id("port", *_port_scope(candidate),
                                       candidate["instance_path"], candidate["marker_handle"])
            candidate.update(coverage_status="candidate", contact_observed=False, in_audit_scope=True)
            physical_ports.append(candidate)
        from dwg_audit.audit.native_pin_binding import bind_candidates
        candidates = [p for p in physical_ports if p["coverage_status"] == "candidate"]
        annotate_candidate_evidence(candidates, wires, artifacts.primitive_segments, getattr(sw, "unregistered_symb2", ()),
                                    (device_internal or {}).get("links", ()))
        bind_candidates(candidates, sw, artifacts.lines, artifacts.pairs, cross_page,
                        primitives=artifacts.primitive_segments, texts=getattr(artifacts, "texts", ()),
                        pages=artifacts.scan.pages)
    from dwg_audit.audit.native_block_recognition import recognize_native_blocks
    xy = lambda x, y: None if x is None or y is None else (x, y)
    recognized = recognize_native_blocks(
        physical_ports, wires, superworks=sw, texts=getattr(artifacts, "texts", ()),
        relations=[{"pair_id": p.pair_id, "sheet_id": p.sheet_id, "left": p.left_value, "right": p.right_value,
                    "status": p.status, "project": _relation_class(p) == "project_relation", "file_id": p.file_id,
                    "left_xy": xy(p.left_coord_x, p.left_coord_y), "right_xy": xy(p.right_coord_x, p.right_coord_y)}
                   for p in artifacts.pairs if p.status != "discard"])
    observation_kinds = {"ports": physical_ports, "wires": wires}
    page_rows = defaultdict(lambda: defaultdict(Counter))
    for field, rows in observation_kinds.items():
        for row in rows:
            page_rows[(row["file_id"], row["sheet_id"])][field][row["coverage_status"]] += 1
    internal_ids = {link["link_id"] for link in (device_internal or {}).get("links", ()) if _proven_internal(link)}
    internal_ids |= recognized["internal_ids"]
    summary = {"schema_version": 1, "project_id": project_id,
               "denominator": "observed_physical_evidence_in_audit_scope", "ground_truth_recall": None,
               "ports": _summary(physical_ports, port=True, internal_ids=internal_ids),
               "wires": _summary(wires, port=False, internal_ids=internal_ids),
               "observed_networks": len(networks), "native_block_recognition": recognized["counts"],
               "pages": [{"file_id": scope[0], "sheet_id": scope[1], **counts}
                         for scope, counts in sorted(page_rows.items())]}
    bindings = [p["pin_binding"] for p in physical_ports if "pin_binding" in p]
    if bindings:
        summary["pin_bindings"] = {
            "relation_counts": dict(sorted(Counter(b["relation"] for b in bindings).items())),
            "physical_pins": sum(bool(b.get("local_number")) for b in bindings),
            "named_component_pins": sum(bool(b.get("component")) for b in bindings),
            "named_peers": sum(bool(b.get("peer", {}).get("identity")) for b in bindings),
            "peer_cross_checks": sum(bool(b.get("peer_cross_checks")) for b in bindings),
            "contact_roles": sum(bool(b.get("contact_role")) for b in bindings),
        }
    return PhysicalCoverage(physical_ports, wires, list(networks.values()), summary)
