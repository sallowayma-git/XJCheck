"""Compare native multi-end component records with the drawn network and other views.

This does not turn a multi-end record into a collection of two-ended wires.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import math

from dwg_audit.audit.native_branch_nets import _SchematicGeometry, _path, _route_port
from dwg_audit.audit.native_branches import _endpoint_key, _native_connection_anchor, is_verified_native_branch
from dwg_audit.audit.native_pin_binding import EXACT, NativePinIndex
from dwg_audit.audit.terminal_identity import parse_device_port
from dwg_audit.extract.superworks_loggen import SYMB2_IDENTITY_SOURCE, SYMB2_STATUS, _parse_cross_label


def _address(value):
    parsed = parse_device_port(value)
    return _endpoint_key(parsed["canonical"] if parsed else value)


def _scope(row):
    return row["file_id"], row["sheet_id"]


def _routes(data):
    for route in getattr(data, "wire_route_rows", ()):
        if (route.get("source_kind") != "LOGGEN" or not route.get("source_handle")
                or not route.get("record_id") or (route.get("end_count") or 0) < 3):
            continue
        ends = json.loads(route["ends_json"])
        unregistered = [end for end in ends if not end.get("category")]
        devices = [end for end in ends if end.get("category") == "装置端子"]
        if (len(unregistered) == 1 and len(devices) == len(ends) - 1
                and len(ends) == route["end_count"] and unregistered[0].get("symb2")
                and all(e.get("terminal_handle") and e.get("port_number") and e.get("device") and e.get("seq")
                        and e.get("file_id") == route["file_id"] for e in ends)):
            yield route, unregistered[0], devices


def _geometry(index, dots, scope):
    lines = []
    for key, candidates in index.lines.items():
        if key[:2] != scope or len(candidates) != 1:
            continue
        line = candidates[0]
        if str(line.layer).upper() == "CONNECT" or line.native_wire_style:
            lines.append({k: getattr(line, k) for k in ("handle", "line_id", "start_x", "start_y", "end_x", "end_y")})
    junctions = [dict(handle=d.handle, x=d.x, y=d.y) for d in dots
                 if (d.file_id, d.sheet_id) == scope and d.validation.get("visible_planar") is True]
    return _SchematicGeometry(lines, (), junctions)


class NativeContactRecords:
    """A one-ended LOGGEN record can verify a lead without naming its other end."""

    def __init__(self, data, index):
        self.index = index
        self.by_wire = defaultdict(list)
        self.dots = data.connect_dots
        self.geometries = {}
        for route in data.wire_route_rows:
            if (route.get("source_kind") != "LOGGEN" or route.get("end_count") != 1
                    or not route.get("record_id") or not route.get("source_handle")):
                continue
            for handle in json.loads(route.get("wire_handles_json") or "[]"):
                self.by_wire[(*_scope(route), handle)].append(route)

    def check(self, scope, binding):
        rows = self.by_wire.get((*scope, binding["wire_handle"]), ())
        if not rows:
            return None
        if len(rows) != 1:
            return dict(status="review", reason="competing_records")
        route = rows[0]
        peer = binding["peer"]
        handles = json.loads(route["wire_handles_json"])
        result = dict(record_id=route["record_id"], source_handle=route["source_handle"], wire_handles=handles)
        ends = json.loads(route["ends_json"])
        label = _parse_cross_label(route["lineno_raw"])
        if not label or label["page_no"] or label["page_name"] or len(ends) != 1:
            return None
        end = ends[0]
        for role, location in (("local", binding), ("peer", peer)):
            if (label["handle"], label["port_number"]) == (location["insert_handle"], location["local_number"]):
                result["reference"] = role
                break
        else:
            return None
        if (not peer.get("port_id") or end.get("file_id") != scope[0]
                or end.get("terminal_handle_kind") != "INSERT" or end.get("category") != peer.get("category")
                or end.get("status") != ("resolved" if peer.get("identity") else "no_identity")
                or (peer.get("identity") and end.get("identity_source") != "sw_port")
                or end.get("terminal_handle") != peer["insert_handle"]
                or end.get("port_number") != peer["local_number"] or end.get("port_ids") != [peer["port_id"]]
                or end.get("identity") != peer.get("identity")):
            return dict(result, status="review", reason="record_peer_mismatch")
        if end.get("device") and end.get("seq") and _address(end["device"] + end["seq"]) != _address(peer.get("identity")):
            return dict(result, status="review", reason="record_number_mismatch")
        if len(handles) > 1:
            if scope not in self.geometries:
                self.geometries[scope] = _geometry(self.index, self.dots, scope)
            geometry = self.geometries[scope]
            seed = geometry.line_id_by_handle.get(binding["wire_handle"])
            members = {geometry.line_id_by_handle.get(h) for h in handles}
            if (not seed or None in members or len(members) != len(handles)
                    or set(geometry.predecessors(seed, tolerance=EXACT)) != members):
                return dict(result, status="review", reason="record_wires_disconnected")
        return dict(result, status="verified")


def _named_pin(index, scope, end):
    matches = [p for p in index.owners.get((*scope, end["terminal_handle"]), ())
               if p.number == end["port_number"]]
    if len(matches) == 1 and index.valid(matches[0]):
        return matches[0]
    return None


def _component_matches(end, component, declared):
    """Use the same raw declaration and text checks on extraction and re-audit."""
    symb = end.get("symb2") or {}
    return bool(component and declared and end.get("device") and end.get("seq")
                and end["device"] + "-" + end["seq"] == declared
                and end.get("status") == SYMB2_STATUS and end.get("identity_source") == SYMB2_IDENTITY_SOURCE
                and not symb.get("rejects") and component.get("identity") == end.get("identity") == symb.get("identity")
                and symb.get("record_device") == end["device"] and symb.get("record_seq") == end["seq"]
                and component.get("label_handle") == symb.get("label_handle")
                and component.get("pin_text_handle") == symb.get("slot_handle")
                and _endpoint_key(component.get("label")) == _endpoint_key(symb.get("label_text"))
                and _endpoint_key(component.get("pin_text")) == _endpoint_key(symb.get("slot_text"))
                and _endpoint_key(declared) == _endpoint_key(component.get("identity")))


def _trace(index, geometry, route, end, devices):
    scope = _scope(route)
    proof = {k: route[k] for k in ("file_id", "sheet_id", "source_handle", "record_id")}
    declared = end["device"] + "-" + end["seq"]
    members = [e["device"] + e["seq"] for e in devices]
    proof.update(declared_component=declared, declared_terminals=members, insert_handle=end["terminal_handle"],
                 declared_sites={e["terminal_handle"]: e["device"] + e["seq"] for e in devices},
                 local_number=end["port_number"], electrical_union_eligible=False)
    pin = _named_pin(index, scope, end)
    if not pin or pin.registered:
        return dict(proof, reason="component_marker_unverified")
    proof.update(pin.location())
    component = index.component(pin)
    if not _component_matches(end, component, declared):
        return dict(proof, reason="component_text_unverified")
    proof["component"] = component
    terminals = {}
    for name, device in zip(members, devices):
        peer = _named_pin(index, scope, device)
        if (not peer or not peer.registered or device.get("status") != "resolved"
                or device.get("identity_source") != "sw_port" or not parse_device_port(name)
                or device.get("port_ids") != [peer.registered.record_id] or name in terminals
                or peer.terminal() != name or device.get("identity") != name):
            return dict(proof, reason="terminal_identity_unverified")
        terminals[name] = peer
    proof["terminals"] = {name: {**p.location(), "port_id": p.registered.record_id}
                          for name, p in terminals.items()}
    seeds = [(c["wire_handle"], c["wire_side"]) for c in pin.contacts
             if c["wire_handle"] in geometry.line_id_by_handle and pin.touches(c["wire_handle"], c["wire_side"])]
    if len(seeds) != 1:
        return dict(proof, reason="source_lead_unverified")
    wire, side = seeds[0]
    proof.update(wire_handle=wire, wire_side=side)
    seed = geometry.line_id_by_handle[wire]
    links = geometry.predecessors(seed, tolerance=EXACT)
    handles = {value: key for key, value in geometry.line_id_by_handle.items()}
    reached = defaultdict(list)
    for line in sorted(links):
        segment = geometry.lines[line]
        for index_side, point in enumerate((segment[:2], segment[2:])):
            nearby = index.at(scope, point)
            if not nearby:
                continue
            if len(nearby) != 1 or math.dist(nearby[0].point, point) > EXACT:
                return dict(proof, reason="ambiguous_branch_contact")
            contact = nearby[0]
            if not contact.touches(handles[line], index_side):
                return dict(proof, reason="branch_contact_unverified")
            reached[contact].append(line)
    proof["paths"] = {name: _path(links, min(reached[t])) for name, t in terminals.items() if t in reached}
    proof["segments"] = {line: list(geometry.lines[line]) for line in sorted(links)}
    if pin not in reached or seed not in reached[pin] or len(proof["paths"]) != len(terminals):
        return dict(proof, reason="drawn_ports_disconnected")
    if set(reached) != {pin, *terminals.values()}:
        return dict(proof, reason="undeclared_branch_contact")
    proof["wire_handles"] = sorted(handles[line] for line in links)
    if proof["wire_handles"] != sorted(json.loads(route.get("wire_handles_json") or "[]")):
        return dict(proof, reason="recorded_segments_mismatch")
    return dict(proof, reason=None)


def current_trace(geometry, proof, row):
    """Check the stored physical trace against the actual findings used in re-audit."""
    seed = geometry.line_id_by_handle.get(proof.get("wire_handle"))
    if not seed or row.get("source_kind") != "LOGGEN":
        return False
    side = proof.get("wire_side")
    if (side not in (0, 1) or not proof.get("point")
            or math.dist(geometry.lines[seed][side * 2:side * 2 + 2], proof["point"]) > EXACT):
        return False
    links = geometry.predecessors(seed, tolerance=EXACT)
    if proof.get("segments") != {line: list(geometry.lines[line]) for line in links}:
        return False
    listed = sorted(json.loads(row.get("wire_handles_json") or "[]"))
    if listed != proof.get("wire_handles") or {geometry.line_id_by_handle.get(h) for h in listed} != set(links):
        return False
    terminals = proof.get("terminals", {})
    matches = set()
    component = proof.get("component") or {}
    ends = json.loads(row["ends_json"])
    if (len(terminals) < 2 or len(ends) != 1 + len(terminals) or len(ends) != row["end_count"]
            or Counter(proof.get("declared_terminals", ())) != Counter(terminals.keys())
            or proof.get("declared_sites") != {v["insert_handle"]: k for k, v in terminals.items()}):
        return False
    component_found = False
    for end in ends:
        if end.get("file_id") != row["file_id"] or end.get("pin") != end.get("port_number"):
            return False
        if end.get("identity_source") == SYMB2_IDENTITY_SOURCE:
            if (component_found or end.get("category")
                    or end.get("terminal_handle") != proof["insert_handle"] or end.get("port_number") != proof["local_number"]
                    or not _component_matches(end, component, proof.get("declared_component"))):
                return False
            component_found = True
            continue
        name = end.get("identity")
        port = _route_port(geometry, end, row["file_id"])
        witness = terminals.get(name)
        if (not port or not witness or port["record_id"] != witness["port_id"]
                or end.get("category") != "装置端子" or not end.get("device") or not end.get("seq")
                or end["device"] + end["seq"] != name or end["terminal_handle"] != witness["insert_handle"]
                or end["port_number"] != witness["local_number"] or port["marker_handle"] != witness["marker_handle"]):
            return False
        center = ((port["start_x"] + port["end_x"]) / 2, (port["start_y"] + port["end_y"]) / 2)
        if math.dist(center, witness["point"]) > EXACT:
            return False
        path = proof.get("paths", {}).get(name)
        if not path or path[-1]["line_id"] not in geometry.contacts(port) & links.keys():
            return False
        if _path(links, path[-1]["line_id"]) != path:
            return False
        matches.add(name)
    return component_found and matches == set(terminals)


def bind_component_nets(data, lines):
    """Collect source-level witnesses once. Re-audit can use them without reopening CAD."""
    for route in getattr(data, "wire_route_rows", ()):
        route.pop("component_net_json", None)
    routes = list(_routes(data))
    if not routes or not getattr(data, "native_symbol_refs", None):
        return
    index = NativePinIndex(data, lines, {_scope(r) for r, _, _ in routes})
    geometries = {}
    for route, end, devices in routes:
        scope = _scope(route)
        if scope not in geometries:
            geometries[scope] = _geometry(index, data.connect_dots, scope)
        proof = _trace(index, geometries[scope], route, end, devices)
        route["component_net_json"] = json.dumps(proof, ensure_ascii=False, allow_nan=False)


def _page_pointers(routes):
    """A PCL references a particular schematic terminal, not necessarily the printed destination."""
    pointers = defaultdict(list)
    for route in routes:
        if route.get("source_kind") != "PCL" or not route.get("source_handle"):
            continue
        ends = json.loads(route["ends_json"])
        if len(ends) != 2:
            continue
        here, far = ends
        if (here.get("role") != "LOCAL" or far.get("role") != "FAR" or far.get("far_source") != "cross_page"
                or here.get("file_id") != route["file_id"] or not far.get("file_id")
                or here["file_id"] == far["file_id"] or far.get("category") not in {"装置端子", "端子"}
                or here.get("terminal_handle") != route.get("owner_handle")
                or here.get("port_number") != route.get("logical_pin")
                or any(e.get("status") != "resolved" or e.get("identity_source") != "sw_port"
                       or len(e.get("port_ids") or ()) != 1 or not e.get("identity") for e in ends)):
            continue
        key = (*_scope(route), here["terminal_handle"], here["port_ids"][0], route["wire_handle"], here["identity"])
        pointers[key].append((far["file_id"], far["terminal_handle"], far["port_ids"][0], far["identity"]))
    return pointers


def _anchor_site(pair, pointers):
    sw = pair.evidence["superworks"]
    key = (pair.file_id, pair.sheet_id, sw["symbol_handle"], sw["port_id"], sw["connect_line_handle"], pair.left_value)
    targets = pointers.get(key, ())
    return targets[0] if len(targets) == 1 else None


def compare_component_nets(proofs, pairs, routes):
    """Both independently drawn pages must reference the same source device port."""
    proofs = list(proofs)
    if not proofs:
        return
    pointers = _page_pointers(routes)
    occurrences = Counter((p["file_id"], _endpoint_key(p["declared_component"]), handle)
                          for p in proofs for handle in p["declared_sites"])
    by_left = defaultdict(list)
    for pair in pairs:
        if _native_connection_anchor(pair) and not pair.evidence.get("sw_conflicts"):
            site = _anchor_site(pair, pointers)
            if site:
                by_left[(site, _address(pair.left_value))].append(pair)
    for proof in proofs:
        local = _scope(proof)
        name = _endpoint_key(proof["declared_component"])
        sites = [site for site, token in by_left if token == name and site[0] == local[0]
                 and proof["declared_sites"].get(site[1]) == site[3]]
        if len(sites) != 1 or occurrences[local[0], name, sites[0][1]] != 1:
            continue
        site = sites[0]
        terminals = {_address(value) for value in proof["declared_terminals"]}
        views = [p for p in by_left[site, name] if p.file_id != local[0] and p.sheet_id != local[1]]
        if len(views) != 1 or len(terminals) != len(proof["declared_terminals"]):
            continue
        view = views[0]
        if _endpoint_key(view.evidence.get("external_endpoint_raw")) != _endpoint_key(view.right_value):
            continue
        branches = []
        destination = _address(view.right_value)
        for address in sorted(terminals):
            rows = by_left.get((site, address), [])
            if not is_verified_native_branch(rows):
                continue
            if (rows[0].file_id in {local[0], view.file_id} or rows[0].sheet_id in {local[1], view.sheet_id}
                    or not all(_address((r.evidence.get("physical_identity_binding") or {}).get("canonical"))
                               == address for r in rows)):
                continue
            expected = (terminals - {address}) | {name}
            actual = {_address(r.right_value) for r in rows}
            if actual == expected:
                branches.append((rows, None))
            elif (address == destination and len(actual - expected) == len(expected - actual) == 1
                  and len(actual) == len(rows)):
                # The verified source port and the component drawing still
                # identify this row even if one of its printed members changed.
                wrong = next(r for r in rows if _address(r.right_value) not in expected)
                branches.append((rows, dict(expected=next(iter(expected - actual)), actual=wrong.right_value,
                                            pair_id=wrong.pair_id)))
        if len(branches) != 1:
            continue
        rows, mismatch = branches[0]
        target = rows[0].left_value
        if proof["reason"] or (destination in terminals and destination != _address(target)):
            status = "review"
        elif mismatch:
            status = "conflict"
        elif destination != _address(target):
            status = "conflict" if parse_device_port(view.right_value) else "review"
        else:
            status = "confirmed"
        result = dict(proof, reference_port_id=site[2], row_mismatch=mismatch)
        if status == "conflict" and mismatch:
            incoming = [p for token in (terminals - {destination}) | {name}
                        for p in by_left.get((site, token), ()) if _address(p.right_value) == destination]
            if len(incoming) == len({_address(p.left_value) for p in incoming}) == len(terminals):
                result["incoming_pair_ids"] = sorted(p.pair_id for p in incoming)
        yield result, view, rows, status


def component_net_issues(context):
    if context.native_branch_nets is None:
        return []
    issues = []
    proofs = context.native_branch_nets.component_routes()
    for proof, view, rows, status in compare_component_nets(proofs, context.pairs, context.native_branch_nets.pointers):
        if status == "confirmed":
            continue
        conflict = status == "conflict"
        name = proof["declared_component"]
        target = rows[0].left_value
        mismatch = proof.get("row_mismatch")
        values = sorted({target, view.right_value}) if target != view.right_value else []
        first = view
        if conflict and mismatch:
            first = next(p for p in rows if p.pair_id == mismatch["pair_id"])
            values = [mismatch["expected"], mismatch["actual"]]
            message = f"背板端子 {target} 的分支标为 {values[1]}，原理图和元件接线图核对结果为 {values[0]}。"
        elif conflict:
            message = f"{name} 在元件接线图标为接至 {view.right_value}，背板和原理图分支指向 {target}。"
        elif proof["reason"] in {"component_text_unverified", "terminal_identity_unverified", "component_marker_unverified"}:
            message = f"{name} 的原生接线记录与图块针脚或编号引用无法相互核实，请核对触点标注。"
        elif proof["reason"]:
            message = f"{name} 的原生分支记录未能在图上完整追通，请核对引线、接点及重叠端子。"
        else:
            message = f"{name} 的元件图和背板所标对端不同，请核对分支接线位置。"
        related = [first, *(p for p in (view, *rows) if p is not first)]
        issue = context.issue_factory.build(
            "R-CROSS-PAGE-CONFLICT", "high" if conflict else "review", first, message,
            title="元件触点跨页去向冲突" if conflict else "元件触点分支待核对",
            explanation=message, related_pairs=related, extra={
                "component_net": proof, "one_to_many_classification": status,
                "sheet_ids": sorted({proof["sheet_id"], *(p.sheet_id for p in related)}),
                "conflicting_values": values,
            })
        sheet = context.sheet_map.get(proof["sheet_id"])
        if sheet and sheet.file_id == proof["file_id"] and proof.get("point"):
            issue.evidence_refs.append(dict(sheet_id=sheet.sheet_id, file_id=sheet.file_id, filename=sheet.filename,
                sheet_no=sheet.sheet_no, sheet_title=sheet.sheet_title, sheet_order=sheet.sheet_order,
                left_value=name, right_value=target, point=proof["point"], source_kind="component_net"))
            issue.sheet_ids = sorted({*issue.sheet_ids, sheet.sheet_id})
        issues.append(issue)
    return issues


def consolidate_net_reviews(issues):
    """Keep the precise contradiction and all locations of the exact same incoming set."""
    conflicts = {}
    for issue in issues:
        proof = (issue.evidence or {}).get("component_net") or {}
        if issue.severity == "critical" and proof.get("incoming_pair_ids"):
            conflicts[tuple(proof["incoming_pair_ids"])] = issue
    if not conflicts:
        return issues
    result = []
    for issue in issues:
        parent = conflicts.get(tuple(sorted([issue.pair_id, *issue.related_pair_ids]))) if (
            issue.rule_id == "R-MANY-TO-ONE" and issue.severity == "review"
            and not issue.evidence.get("native_branch_net_failures") and issue.pair_id) else None
        if parent is None:
            result.append(issue)
        else:
            for ref in issue.evidence_refs:
                if ref.get("pair_id") and ref["pair_id"] not in {parent.pair_id, *parent.related_pair_ids}:
                    parent.related_pair_ids.append(ref["pair_id"])
                    parent.evidence_refs.append(ref)
            parent.sheet_ids = sorted(set(parent.sheet_ids) | set(issue.sheet_ids))
    return result
