"""Resolve a strip row's SuperWORKS destination text to its stated page, INSERT and physical pin.

Registered terminals use the existing continuity and coverage rules. A target that names the row or
its destination may count toward coverage. Short bridges, reciprocal references and terminal ranges
can explain differences in the terminal names.

Other native pins require an independently verified label/slot or the single named terminal reached
by the same drawn segment. Source evidence comes from a reciprocal strip reference and a verified
local pair. An unpaired row may be corroborated by one adjacent row on a proved physical short bridge
when both rows reference the same target. The ordinary audit reports established disagreements with
locations on both pages. Cross-page continuity creates no wire pairs.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict, deque

TERMINAL_CATEGORIES = frozenset({"端子", "装置端子"})
RELATION_CONN = "continuity_conn"
RELATION_ROW = "continuity_row"
RELATION_GROUP = "continuity_group"
CANDIDATE_CONSUMED = "contradiction_candidate"
CANDIDATE_FREE = "identity_mismatch_unconsumed"
_PAGE_NUMBER = re.compile(r"\s*(\d+)")
_VALUE_SEPARATOR = re.compile(r"[,，;；]")
_RANGE_LABEL = re.compile(r"(.+?)(\d+)[~～](\d+)")
_MAX_RANGE_MEMBERS = 200
# Short bridge geometry (drawn on the terminal-strip page): a circle at the centre of each row cell, and
# segments of this length from a circle edge to the cell boundary.
_ROW_CENTRE_OFFSET = 1.5
_ROW_NUMBER_TO_CIRCLE = 3.5
_CIRCLE_RADIUS = 0.75
_SEGMENT_LENGTH = 1.75
_TOL = 0.05


def _text(value) -> str:
    if value is None or (isinstance(value, float) and value != value):
        return ""
    return str(value).strip()


def _key(value) -> str:
    return _text(value).casefold()


def page_number(page_name) -> str | None:
    """Leading page number of a destination text ("13 非电量信号输出回路3" -> "13")."""
    match = _PAGE_NUMBER.match(_text(page_name))
    return str(int(match.group(1))) if match else None


def expand_identity(value) -> set[str]:
    """Casefold identity keys a strip value names: 'U3D7~8' -> {'u3d7~8', 'u3d7', 'u3d8'}."""
    text = _text(value)
    if not text:
        return set()
    keys = {text.casefold()}
    match = _RANGE_LABEL.fullmatch(text)
    if match and 0 <= int(match[3]) - int(match[2]) < _MAX_RANGE_MEMBERS:
        keys.update(f"{match[1]}{number}".casefold() for number in range(int(match[2]), int(match[3]) + 1))
    return keys


def _connection_values(connections) -> set[str]:
    values = set()
    for connection in connections:
        for part in _VALUE_SEPARATOR.split(_text(connection.get("normalized") or connection.get("value"))):
            part = part.strip().strip("&").strip()
            if part:
                values.add(part.casefold())
    return values


def short_bridge_pairs(strip_rows, lines) -> list[tuple[str, str]]:
    """Consecutive strip rows joined by a short bridge drawn on their strip page.

    strip_rows: dicts with record_id, file_id, group (the strip table key, e.g. the header handle), x, y (the
        row text position). lines: dicts with file_id, x0, y0, x1, y1 (the drawn LINE segments of the pages).

    Two rows of one table are joined when both halves of the bridge exist at the boundary between them, at the
    same x: a vertical segment from the upper circle's lower edge to the boundary and one from the boundary to
    the lower circle's upper edge. Geometry only; the colour of the bridge is not stored in the findings.
    """
    return [(a, b) for a, b, _ in _short_bridges(strip_rows, lines)]


def verified_short_bridges(strip_rows, lines, circles) -> dict:
    """Short bridges with unique segment halves and two anchored source circles."""
    return {tuple(sorted((a, b))): proof for a, b, proof in _short_bridges(strip_rows, lines, circles)}


def _short_bridges(strip_rows, lines, circles=None):
    circle_centres = defaultdict(list)
    for circle in circles or ():
        if abs(circle["radius"] - _CIRCLE_RADIUS) <= _TOL:
            circle_centres[circle["file_id"]].append(circle)
    vertical = defaultdict(list)
    for line in lines:
        if abs(float(line["x0"]) - float(line["x1"])) > 0.01:
            continue
        lo, hi = sorted((float(line["y0"]), float(line["y1"])))
        if abs((hi - lo) - _SEGMENT_LENGTH) <= 0.02:
            vertical[line["file_id"]].append((float(line["x0"]), lo, hi, line.get("handle")))
    tables = defaultdict(list)
    for row in strip_rows:
        if row.get("x") is None or row.get("y") is None or row.get("group") is None:
            continue
        tables[(row["file_id"], row["group"])].append(row)
    for (file_id, _), rows in tables.items():
        segments = vertical.get(file_id)
        if not segments or len(rows) < 2:
            continue
        rows = sorted(rows, key=lambda r: -(float(r["y"]) + _ROW_CENTRE_OFFSET))
        for upper, lower in zip(rows, rows[1:]):
            cu = float(upper["y"]) + _ROW_CENTRE_OFFSET
            cl = float(lower["y"]) + _ROW_CENTRE_OFFSET
            if abs((cu - cl) - 5.0) > _TOL:
                continue
            mid = (cu + cl) / 2
            up_end, low_end = cu - _CIRCLE_RADIUS, cl + _CIRCLE_RADIUS
            up = [(x, handle) for x, lo, hi, handle in segments if _near_pair(lo, hi, mid, up_end)]
            low = [(x, handle) for x, lo, hi, handle in segments if _near_pair(lo, hi, mid, low_end)]
            shared = [(x, h1, h2) for x, h1 in up for x2, h2 in low if abs(x - x2) <= _TOL]
            if circles is None:
                if shared:
                    yield upper["record_id"], lower["record_id"], {}
                continue
            proofs = []
            for x, h1, h2 in shared:
                if not h1 or not h2:
                    continue
                circle_handles = []
                for row, centre in ((upper, cu), (lower, cl)):
                    row_x = float(row["x"])
                    if abs(abs(row_x - x) - _ROW_NUMBER_TO_CIRCLE) > _TOL:
                        break
                    hits = [c["handle"] for c in circle_centres[file_id]
                            if abs(c["x"] - x) <= _TOL and abs(c["y"] - centre) <= _TOL]
                    if len(hits) != 1:
                        break
                    circle_handles.extend(hits)
                if len(circle_handles) == 2:
                    proofs.append({"line_handles": [h1, h2], "circle_handles": circle_handles})
            if len(proofs) == 1:
                yield upper["record_id"], lower["record_id"], proofs[0]


def _near_pair(lo, hi, a, b) -> bool:
    return (abs(lo - min(a, b)) <= _TOL and abs(hi - max(a, b)) <= _TOL)


def _bridge_paths(source, neighbours):
    """Trace the physical short-bridge chain and preserve each hop."""
    paths = {source: []}
    previous = {source: None}
    pending = deque([source])
    cyclic = False
    while pending:
        current = pending.popleft()
        for other, proof in neighbours.get(current, {}).items():
            if other == previous[current]:
                continue
            if other in paths:
                cyclic = True
                continue
            paths[other] = [*paths[current], {
                **proof, "from_strip_record_id": current, "to_strip_record_id": other,
            }]
            previous[other] = current
            pending.append(other)
    del paths[source]
    return paths, cyclic


def _unique_claim_slot(identity, claims_by_slot):
    return [claims for claims in claims_by_slot.values() if identity in claims] == [{identity}]


class _Components:
    def __init__(self):
        self._parent = {}

    def find(self, item):
        self._parent.setdefault(item, item)
        while self._parent[item] != item:
            self._parent[item] = self._parent[self._parent[item]]
            item = self._parent[item]
        return item

    def union(self, a, b):
        root_a, root_b = self.find(a), self.find(b)
        if root_a != root_b:
            self._parent[root_a] = root_b

    def members_by_root(self):
        out = defaultdict(set)
        for item in list(self._parent):
            out[self.find(item)].add(item)
        return out


def build_cross_page_links(
    strip_rows, ports, pairs, pages, bridges=(), *, inserts=(), native_ports=(), verified_bridges=None,
) -> dict:
    """Continuity links, equivalence, candidates and coverage for the cross-page references of strip rows.

    strip_rows: dicts with record_id, sheet_id, file_id, endpoint_identity, connections (dicts with text_id and
        value/normalized) and cross_page_refs (dicts with handle, port_number, page_name).
    ports: dicts with record_id, file_id, sheet_id, insert_handle, port_number, endpoint_identity, category and
        has_wire_contact.
    pairs: dicts with pair_id, status, sheet_id, left_value, right_value, left_text_id, right_text_id,
        left_port_ids and right_port_ids. Discard pairs are ignored.
    pages: dicts with file_id and sheet_no.
    bridges: pairs of strip-row record_ids that are electrically joined on their page (see short_bridge_pairs).

    Inserts supply physical presence even when extraction found no eligible terminal. Native ports carry
    independent marker evidence for targets outside the registered terminal set.

    ``covered`` maps a registered target port id to the link ids that cover it. Unresolved references retain
    their physical source anchor, resolution status, and any candidate locations.
    """
    stats = Counter()
    unresolved = []
    files_by_page = defaultdict(set)
    for page in pages:
        number = page_number(page.get("sheet_no"))
        if number:
            files_by_page[number].add(page["file_id"])
    ports_by_key = defaultdict(list)
    handles_by_file = defaultdict(set)
    categories_by_identity = defaultdict(set)
    for insert in inserts:
        handles_by_file[insert["file_id"]].add(_text(insert["insert_handle"]).upper())
    for port in (*ports, *native_ports):
        handle = _text(port["insert_handle"]).upper()
        ports_by_key[(port["file_id"], handle, _text(port["port_number"]))].append(port)
        handles_by_file[port["file_id"]].add(handle)
        if port.get("endpoint_identity"):
            categories_by_identity[_key(port["endpoint_identity"])].add(port["category"])
    consumers = defaultdict(list)
    pairs_by_text = defaultdict(list)
    for pair in pairs:
        if _text(pair.get("status")) == "discard":
            continue
        for side in ("left", "right"):
            for port_id in pair.get(f"{side}_port_ids") or []:
                consumers[port_id].append((pair, side))
            text_id = _text(pair.get(f"{side}_text_id"))
            if text_id:
                pairs_by_text[(pair["sheet_id"], text_id)].append((pair, side))

    # Equivalence of strip rows: bridge components, plus one-hop reciprocal references.
    strips = {row["record_id"]: row for row in strip_rows}
    far_of = {rid: _connection_values(row.get("connections") or []) for rid, row in strips.items()}
    components = _Components()
    for rid in strips:
        components.find(rid)
    bridged = 0
    for upper, lower in bridges:
        if upper in strips and lower in strips:
            components.union(upper, lower)
            bridged += 1
    stats["bridge_links"] = bridged
    members_of = components.members_by_root()

    def members(rid):
        return members_of.get(components.find(rid), {rid})
    identity_index = defaultdict(set)
    for rid, row in strips.items():
        for key in expand_identity(row.get("endpoint_identity")):
            identity_index[key].add(rid)
    reciprocal = defaultdict(set)
    for rid, row in strips.items():
        own = expand_identity(row.get("endpoint_identity"))
        for value in far_of[rid]:
            for other in identity_index.get(value, ()):
                if other != rid and far_of[other] & own:
                    reciprocal[rid].add(other)

    group_cache = {}

    def group_of(rid):
        if rid not in group_cache:
            member_set = members(rid)
            ident, far = set(), set()
            for m in member_set:
                ident |= expand_identity(strips[m].get("endpoint_identity"))
                far |= {k for v in far_of[m] for k in expand_identity(v)}
            hop_ident, hop_far = set(), set()
            for m in member_set:
                for other in reciprocal.get(m, ()):
                    for o in members(other):
                        hop_ident |= expand_identity(strips[o].get("endpoint_identity"))
                        hop_far |= {k for v in far_of[o] for k in expand_identity(v)}
            group_cache[rid] = (ident, far, hop_ident, hop_far)
        return group_cache[rid]

    # First pass: resolve every cross-page reference of a strip row that has a supporting pair. Each claim is
    # kept with its target port, so a port claimed by two or more rows can be recognised as a shared node.
    resolved = []
    claimants = defaultdict(set)
    proven_neighbours = defaultdict(dict)
    for (a, b), proof in (verified_bridges or {}).items():
        proven_neighbours[a][b] = proof
        proven_neighbours[b][a] = proof

    def unresolved_ref(reference, status, **details):
        stats[status] += 1
        unresolved.append({**reference, **details, "status": status})

    source_by_row = {}
    for row in strip_rows:
        row_key = _key(row.get("endpoint_identity"))
        connections = row.get("connections") or []
        supporting = {}
        source_claims = defaultdict(set)
        claims_by_slot = defaultdict(set)
        for connection in connections:
            for pair, side in pairs_by_text.get((row["sheet_id"], _text(connection.get("text_id"))), []):
                supporting[pair["pair_id"]] = (pair, side)
                target_value = pair.get(f"{side}_value")
                other = "right" if side == "left" else "left"
                if (row.get("verified_strip") and connection.get("reciprocal_ok") and pair.get("verified_strip_pair")
                        and pair.get("strip_row_id") == row["record_id"] and _key(target_value)
                        and row_key == _key(pair.get(f"{other}_value"))
                        and _key(target_value) == _key(connection.get("normalized") or connection.get("value"))):
                    source_claims[_key(target_value)].add(pair["pair_id"])
                    claims_by_slot[(connection.get("side"), connection.get("branch"))].add(_key(target_value))
        far = _connection_values(connections)
        for pair, side in supporting.values():
            other = pair.get("right_value") if side == "left" else pair.get("left_value")
            if _key(other):
                far.add(_key(other))
        far.discard(row_key)
        source_by_row[row["record_id"]] = supporting, source_claims, far, claims_by_slot

    def reference_key(ref):
        return _text(ref.get("handle")).upper(), _text(ref.get("port_number")), page_number(ref.get("page_name"))

    def find_bridge_support(row_id, key, target, target_key):
        paths, cyclic = _bridge_paths(row_id, proven_neighbours)
        peer = target.get("wire_peer") or {}
        strip_peer = expand_identity(peer.get("identity")) if peer.get("category") == "端子" else set()
        anchors = []
        for other_id in paths:
            other = strips[other_id]
            _, other_claims, _, other_slots = source_by_row[other_id]
            matching = [r for r in other.get("cross_page_refs") or ()
                        if r.get("reciprocal_ok") and reference_key(r) == key]
            if not other_claims or len(matching) != 1:
                continue
            if strip_peer and not (strip_peer & expand_identity(other.get("endpoint_identity"))):
                continue
            anchors.append((other_id, matching[0], other_claims, other_slots))
        agreeing = [anchor for anchor in anchors if target_key in anchor[2]]
        if not agreeing:
            return None, None
        if cyclic or len(agreeing) != 1 or (strip_peer and len(anchors) != 1):
            return None, "ambiguous_source_bridge"
        other_id, other_ref, other_claims, other_slots = agreeing[0]
        if not _unique_claim_slot(target_key, other_slots):
            return None, "source_bridge_claim_conflict"
        steps = paths[other_id]
        proof = {
            "line_handles": [handle for step in steps for handle in step["line_handles"]],
            "circle_handles": list(dict.fromkeys(handle for step in steps for handle in step["circle_handles"])),
            "steps": steps, "strip_record_id": other_id, "strip_row_handle": strips[other_id].get("row_handle"),
            "ref_text_handle": other_ref.get("text_handle"), "pair_ids": sorted(other_claims[target_key]),
        }
        return proof, None

    for row in strip_rows:
        refs = row.get("cross_page_refs") or []
        row_key = _key(row.get("endpoint_identity"))
        supporting, source_claims, far, claims_by_slot = source_by_row[row["record_id"]]
        for ref in refs:
            stats["refs"] += 1
            handle, port_number, number = reference_key(ref)
            reference = {
                "strip_record_id": row["record_id"], "strip_sheet_id": row["sheet_id"], "strip_file_id": row["file_id"],
                "strip_identity": _text(row.get("endpoint_identity")), "strip_row_handle": row.get("row_handle"),
                "ref_handle": handle, "ref_port_number": port_number, "ref_page_no": number,
                "ref_text_handle": ref.get("text_handle"),
            }
            if number is None:
                unresolved_ref(reference, "no_page_number")
                continue
            files = files_by_page.get(number, set())
            if not files:
                unresolved_ref(reference, "page_not_in_project")
                continue
            hits = sorted(f for f in files if handle in handles_by_file.get(f, ()))
            if not hits:
                elsewhere = any(handle in handles for file_id, handles in handles_by_file.items() if file_id not in files)
                unresolved_ref(reference, "handle_on_other_page" if elsewhere else "target_absent",
                               detail="target_insert_absent")
                continue
            if len(hits) > 1:
                unresolved_ref(reference, "ambiguous_page", candidate_file_ids=hits)
                continue
            if hits[0] == row["file_id"]:
                unresolved_ref(reference, "same_page", target_file_id=hits[0])
                continue
            target_hits = ports_by_key.get((hits[0], handle, port_number), ())
            if not target_hits:
                unresolved_ref(reference, "target_port_absent", target_file_id=hits[0])
                continue
            if len(target_hits) > 1:
                unresolved_ref(reference, "ambiguous_port", target_file_id=hits[0],
                               candidate_port_ids=sorted(port["record_id"] for port in target_hits))
                continue
            target = target_hits[0]
            target_refs = {key: target.get(key) for key in ("target_marker_handle", "target_wire_handle", "target_point")}
            target_refs.update(target_file_id=hits[0], target_sheet_id=target["sheet_id"], target_port_id=target["record_id"])
            if not target.get("native_target") and target.get("category") not in TERMINAL_CATEGORIES:
                unresolved_ref(reference, "target_not_terminal", **target_refs)
                continue
            target_key = _key(target.get("endpoint_identity"))
            if not target_key:
                detail = target.get("native_resolution")
                unresolved_ref(reference, "ambiguous_target_evidence" if (detail or "").startswith("ambiguous")
                               else "target_no_identity", detail=detail, **target_refs)
                continue
            bridge_support = None
            if target.get("native_target"):
                target_refs.update(target_identity=_text(target.get("endpoint_identity")),
                                   native_resolution=target["native_resolution"])
                if not row.get("verified_strip") or not ref.get("reciprocal_ok"):
                    unresolved_ref(reference, "source_reference_unverified", **target_refs)
                    continue
                if target_key in source_claims and not _unique_claim_slot(target_key, claims_by_slot):
                    unresolved_ref(reference, "source_reference_claim_conflict", **target_refs)
                    continue
                needs_bridge = target_key not in source_claims and (target_key != row_key or not source_claims)
                if needs_bridge:
                    bridge_support, bridge_problem = find_bridge_support(
                        row["record_id"], (handle, port_number, number), target, target_key,
                    )
                    if bridge_problem:
                        unresolved_ref(reference, bridge_problem, **target_refs)
                        continue
                if not source_claims and (not bridge_support or row.get("connections")):
                    status = "row_has_no_verified_strip_pair" if supporting else "row_has_no_strip_pair"
                    unresolved_ref(reference, status, **target_refs)
                    continue
            elif not supporting:
                unresolved_ref(reference, "row_has_no_strip_pair", **target_refs)
                continue
            claimants[target["record_id"]].add(row["record_id"])
            resolved.append({"row": row, "row_key": row_key, "far": far, "supporting": supporting,
                             "reference": reference, "target_refs": target_refs, "target": target,
                             "target_key": target_key, "source_claims": source_claims, "bridge_support": bridge_support})

    # Second pass: classify each claim against the row's own identity, its far values and its equivalence group.
    links, candidates = [], []
    claims = defaultdict(list)
    for item in resolved:
        row, row_key, far = item["row"], item["row_key"], item["far"]
        target, target_key = item["target"], item["target_key"]
        supporting = item["supporting"]
        source_claims = item["source_claims"]
        reference = item["reference"]
        target_consumers = consumers.get(target["record_id"], [])
        other_raw = set()
        other_values = set()
        for pair, side in target_consumers:
            other = pair.get("right_value") if side == "left" else pair.get("left_value")
            if _key(other) and _key(other) != target_key:
                other_raw.add(_key(other))
                other_values |= expand_identity(other)
        wire_peer_identity = (target.get("wire_peer") or {}).get("identity")
        if wire_peer_identity and _key(wire_peer_identity) != target_key:
            other_values |= expand_identity(wire_peer_identity)
        comparison_far = set(source_claims) if target.get("native_target") else far
        explained = {row_key} | comparison_far
        link_parts = [reference["strip_record_id"], reference["ref_handle"], reference["ref_port_number"]]
        same_handle_pin = sum(reference_key(ref)[:2] == tuple(link_parts[1:]) for ref in row["cross_page_refs"])
        if same_handle_pin > 1:
            link_parts.extend(_text(reference[name]) for name in ("ref_page_no", "ref_text_handle"))
        link_id = "XPL:" + hashlib.sha1("|".join(link_parts).encode("utf-8")).hexdigest()[:16]
        record = {
            "link_id": link_id, **reference, **item["target_refs"],
            "target_identity": _text(target.get("endpoint_identity")),
            "target_wire_contact": bool(target.get("has_wire_contact")),
            "far_values": sorted(far), "supporting_pair_ids": sorted(supporting),
            "consumer_pair_ids": sorted({pair["pair_id"] for pair, _ in target_consumers}),
            "consumer_other_values": sorted(other_raw),
        }
        if target.get("native_target"):
            record.update(
                native_resolution=target["native_resolution"], target_category=target["category"],
                source_claims={value: sorted(ids) for value, ids in source_claims.items()},
                wire_peer=target.get("wire_peer"), target_wire_record_handle=target.get("target_wire_record_handle"),
                target_label_handle=target.get("target_label_handle"), target_pin_text_handle=target.get("target_pin_text_handle"),
                target_pin_identity=record["target_identity"] if target["native_resolution"] == "verified_slot" else None,
            )
        bridge_support = item["bridge_support"]
        if bridge_support:
            record.update(relation=RELATION_GROUP, equivalence="verified_strip_short_bridge",
                          source_short_bridge=bridge_support, candidate=None, covers_target=False)
            stats[f"{RELATION_GROUP}:verified_strip_short_bridge"] += 1
            links.append(record)
            continue
        if target_key == row_key:
            record["relation"] = RELATION_ROW
        elif target_key in comparison_far:
            record["relation"] = RELATION_CONN
        else:
            record["relation"] = "differs"
            if not far:
                stats["differs_without_far_value"] += 1
                continue
            if target_consumers and not other_raw:
                # The consumer's other end carries no value: nothing to compare, so no evidence either way.
                stats["consumer_other_empty"] += 1
                continue
            if target_consumers and (other_values & explained):
                stats["differs:consumed_agrees_with_row_or_far"] += 1
                continue
            native = target.get("native_target")
            group_ident, group_far, hop_ident, hop_far = (set(), set(), set(), set()) if native else group_of(row["record_id"])
            target_keys = expand_identity(target.get("endpoint_identity"))
            reason = None
            if native and other_values & explained:
                reason = "wire_peer_agrees"
            elif native and any(target_key in expand_identity(value) for value in comparison_far):
                reason = "target_in_range"
            elif target_keys & group_ident:
                reason = "target_in_group"
            elif target_keys & group_far:
                reason = "target_in_group_far"
            elif other_values & (group_ident | group_far):
                reason = "other_in_group"
            elif target_keys & (hop_ident | hop_far):
                reason = "target_in_hop"
            elif other_values & (hop_ident | hop_far):
                reason = "other_in_hop"
            elif target_consumers and len(claimants[target["record_id"]]) >= 2:
                # A claimed port whose own wire is known: the claimants and that wire meet on one node.
                reason = "shared_target_node"
            if reason is not None:
                record["relation"] = RELATION_GROUP
                record["equivalence"] = reason
                record["candidate"] = None
                record["covers_target"] = False
                stats[f"{RELATION_GROUP}:{reason}"] += 1
                links.append(record)
                continue
            if target_consumers:
                record["candidate"] = CANDIDATE_CONSUMED
            else:
                record["candidate"] = CANDIDATE_FREE
            if target.get("native_target"):
                record["determinate"] = (
                    len(source_claims) == 1
                    and len(row.get("cross_page_refs") or ()) == 1
                    and categories_by_identity[next(iter(source_claims))] == {target["category"]}
                )
            stats["candidate:" + record["candidate"]] += 1
            candidates.append(record)
            continue
        record["candidate"] = None
        record["covers_target"] = bool(not target.get("native_target") and not target_consumers and record["target_wire_contact"])
        if record["covers_target"]:
            claims[target["record_id"]].append(link_id)
            stats[f"{record['relation']}:covers"] += 1
        elif target_consumers:
            stats[f"{record['relation']}:target_already_consumed"] += 1
            if not (other_values & explained):
                # Informational only: the identity agrees, but the target's own wire goes elsewhere.
                stats[f"{record['relation']}:target_consumer_other_differs"] += 1
        elif not record["target_wire_contact"]:
            stats[f"{record['relation']}:no_wire_contact"] += 1
        links.append(record)

    covered = {}
    by_id = {link["link_id"]: link for link in links}
    for port_id, link_ids in claims.items():
        if len(link_ids) > 1:
            stats["multi_claim_not_covered"] += 1
            for link_id in link_ids:
                by_id[link_id]["covers_target"] = False
            continue
        covered[port_id] = link_ids
    stats["covered_targets"] = len(covered)
    return {"links": links, "candidates": candidates, "stats": dict(stats), "covered": covered, "unresolved": unresolved}


def build_cross_page_reference_issues(context, candidates):
    """Use independently verified disagreements between a strip claim and its physical reference."""
    by_id = {pair.pair_id: pair for pair in context.pairs}
    issues = []
    for candidate in candidates:
        if candidate.get("determinate") is not True:
            continue
        claims = json.loads(candidate["source_claims"])
        (expected, pair_ids), = claims.items()
        sources = [
            pair for pair_id in pair_ids
            if (pair := by_id.get(pair_id)) is not None and pair.status == "pass"
            and pair.confidence >= context.high_threshold
            and pair.file_id == candidate["strip_file_id"] and pair.sheet_id == candidate["strip_sheet_id"]
            and {_key(pair.left_value), _key(pair.right_value)} == {expected, _key(candidate["strip_identity"])}
        ]
        target_sheet = context.sheet_map.get(candidate["target_sheet_id"])
        if not sources or target_sheet is None or candidate["target_file_id"] != target_sheet.file_id:
            continue
        source = sources[0]
        target_identity = candidate["target_identity"]
        expected_value = next(value for value in (source.left_value, source.right_value) if _key(value) == expected)
        detail = {key: candidate[key] for key in (
            "link_id", "strip_row_handle", "ref_handle", "ref_port_number", "ref_page_no", "ref_text_handle",
            "target_port_id", "target_marker_handle", "target_wire_handle", "native_resolution",
        )}
        for key in ("target_label_handle", "target_pin_text_handle", "target_wire_record_handle", "target_pin_identity"):
            if isinstance(candidate.get(key), str):
                detail[key] = candidate[key]
        peer = candidate.get("wire_peer")
        if isinstance(peer, str):
            detail["wire_peer"] = json.loads(peer)
        issue = context.issue_factory.build(
            "R-CROSS-PAGE-CONFLICT", "critical", source,
            "Terminal strip destination disagrees with its verified cross-page reference.",
            title="端子排跨页引用与接线标注不一致",
            explanation=f"端子排标注为 {expected_value}，引用的目标针脚或其相接导线核验为 {target_identity}。",
            recommended_action="核对端子排行的去向标注和目标页的针脚、接线。",
            related_pairs=sources,
            extra={"cross_page_reference": detail, "one_to_many_classification": "conflict",
                   "conflicting_values": sorted({expected_value, target_identity})},
        )
        issue.sheet_ids = sorted(set(issue.sheet_ids) | {target_sheet.sheet_id})
        issue.evidence_refs.append({
            "source_kind": "cross_page_reference_target",
            "sheet_id": target_sheet.sheet_id, "file_id": target_sheet.file_id,
            "filename": target_sheet.filename, "sheet_no": target_sheet.sheet_no,
            "sheet_order": target_sheet.sheet_order, "sheet_title": target_sheet.sheet_title,
            "left_value": target_identity, "right_value": candidate["strip_identity"],
            "point": json.loads(candidate["target_point"]),
            "peer_point": (detail.get("wire_peer") or {}).get("point"),
        })
        issues.append(issue)
    return issues
