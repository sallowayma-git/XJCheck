"""Name the far end of still-unresolved ports from native SuperWORKS metadata.

``build_physical_coverage`` leaves many contacted ports unresolved although the drawing already names what sits at
the other end of their wire: an unregistered SYMB2 block carries a label and numbered TERMPOINTs, and project pairs
already name many ends. For each such port the first rule that holds wins:

- ``paired_on_sheet``: a passed pair of the same sheet prints this port's name right beside it;
- ``confirmed_elsewhere``: a passed pair on ANOTHER sheet names the two ends of this port's review pair;
- ``native_block_pin``: the only far end is a block pin, and a passed pair on ANOTHER sheet names the same two ends;
- ``drawn_pair``: the drawn net reaches an end that a passed project pair joins to this port's name;
- ``device_internal``: an element labelled with its device, or every end of a small closed net belongs to one
  device, or the inner side of a device terminal whose outer side is paired;
- ``unnamed_equipment``: the port is, or its closed net only reaches, a ground or an element drawn without any name;
- ``no_external_connection``: a device terminal's wire is a short stub that no other sheet refers to.

It only adds coverage relations to unresolved port and wire rows. Pairs, issues, candidates and decided ports are
never changed, and nothing is merged electrically.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from dwg_audit.audit.superworks_device_internal import (
    CONTACT_TOLERANCE_FACTOR, DEVICE_CATEGORY, DEVICE_INTERNAL, INTERNAL_CATEGORIES,
    device_internal_verdict, label_of,
)
from dwg_audit.domain.models import dxf_text_visibility, is_invisible_text

_UNRESOLVED = ("connected_unresolved", "review_only")
_JOINT_TOL = 0.1
_BODY_TOL = 0.05
_PORT_TOL = 0.25
_TIE_TOL = 0.05
_CELL = 5.0
_MAX_WALK = 400
_MAX_INTERNAL_WIRES = 8
_STUB_FACTOR = 3.0
_LABEL_REACH = 9.0
_RANGE_LIMIT = 40
_PAIR_REACH = 12.0
_GROUND = "接地"
_TERMINAL = "端子"
_PRINTED = re.compile(r"\d{1,2}")
_RANGE = re.compile(r"(.*?)(\d+)~(\d+)")
_MARKERS = re.compile(r"^[@&*\s]+|[@&*\s]+$")
_HYPHEN = re.compile(r"(?<=[a-z])-(?=\d)")


@dataclass(slots=True)
class _Pin:
    key: tuple[str, int]
    block: dict
    number: str
    points: list
    reach: float
    printed: str | None = None
    used: str | None = None


@dataclass(slots=True)
class _Net:
    wires: list = field(default_factory=list)
    ports: dict = field(default_factory=dict)
    pins: dict = field(default_factory=dict)
    loose: bool = False


def _cell(point, size=_CELL):
    return math.floor(point[0] / size), math.floor(point[1] / size)


def _around(cell):
    return ((cell[0] + i, cell[1] + j) for i in (-1, 0, 1) for j in (-1, 0, 1))


def _segment_distance(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length)) if length else 0.0
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def _segment_cells(a, b):
    """Cells a segment passes through, column by column, so oblique wires cost no more than straight ones."""
    (x0, y0), (x1, y1) = sorted((tuple(a), tuple(b)))
    for i in range(math.floor((x0 - _BODY_TOL) / _CELL), math.floor((x1 + _BODY_TOL) / _CELL) + 1):
        if x1 - x0 > _BODY_TOL:
            ys = [y0 + (y1 - y0) * (min(max(x, x0), x1) - x0) / (x1 - x0)
                  for x in (i * _CELL - _BODY_TOL, (i + 1) * _CELL + _BODY_TOL)]
        else:
            ys = [y0, y1]
        for j in range(math.floor((min(ys) - _BODY_TOL) / _CELL), math.floor((max(ys) + _BODY_TOL) / _CELL) + 1):
            yield i, j


def _names(value):
    """A terminal name and, for a short range such as ``4Q1D28~32``, its members.

    Sheet markers around the name and a hyphen between a letter and a digit do not distinguish names.
    """
    value = _HYPHEN.sub("", _MARKERS.sub("", str(value or "").casefold()))
    if not value:
        return frozenset()
    names, match = {value}, _RANGE.fullmatch(value)
    if match and 0 < int(match[3]) - int(match[2]) < _RANGE_LIMIT:
        names.update(f"{match[1]}{number}" for number in range(int(match[2]), int(match[3]) + 1))
    return frozenset(names)


def _stable_id(prefix, *parts):
    text = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return prefix + hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def _sw_index(superworks):
    """Native facts by record id, and the device labels of each file (labels carried by device terminals)."""
    native = [{name: getattr(port, name, None) for name in (
        "record_id", "file_id", "category", "label", "endpoint_identity", "start_x", "start_y", "end_x", "end_y")}
        for port in getattr(superworks, "ports", ())]
    native += [port for part in getattr(superworks, "part_instances", ()) for port in getattr(part, "ports", ())]
    # A label may already be the full terminal name ("1-1n508") where no separate pin text is printed.
    prefixes = {str(label).casefold() for port in native if port.get("category") == DEVICE_CATEGORY
                and port.get("endpoint_identity") for label, resolved in [label_of(port)] if resolved and label
                and str(label).casefold() != str(port["endpoint_identity"]).casefold()}
    facts, devices = {}, defaultdict(set)
    for port in native:
        label, resolved = label_of(port)
        identity = str(port.get("endpoint_identity") or "").strip()
        full_name = bool(not identity and resolved and label and port.get("category") == DEVICE_CATEGORY
                         and label.casefold() not in prefixes and any(
            re.fullmatch(re.escape(prefix) + r"[a-z]*\d+", label.casefold()) for prefix in prefixes))
        ends = [port.get(name) for name in ("start_x", "start_y", "end_x", "end_y")]
        facts[port.get("record_id")] = {
            "category": port.get("category") or "", "identity": label if full_name else identity,
            "label": label if resolved else "",
            "length": math.dist(ends[:2], ends[2:]) if all(v is not None for v in ends) else 0.0,
        }
        if resolved and label and not full_name and port.get("category") == DEVICE_CATEGORY:
            devices[port.get("file_id")].add(label.casefold())
    return facts, devices


def _facts_of(port, facts):
    return next((facts[key] for key in sorted(port.get("producer_ids", ())) if key in facts), None)


def _identity(port, facts):
    native = _facts_of(port, facts)
    return (native and native["identity"]) or next(iter(port.get("endpoint_aliases") or ()), "")


def _port_owner(port, facts, devices):
    native = _facts_of(port, facts)
    if not native or native["label"].casefold() not in devices:
        return None
    label, category = native["label"], native["category"]
    if category == DEVICE_CATEGORY:
        return label.casefold() if native["identity"].casefold().startswith(label.casefold()) else None
    if category not in INTERNAL_CATEGORIES:
        return None
    # Ask the shared device-internal rule whether this element's identity names something else.
    terminal = {"category": DEVICE_CATEGORY, "identity": f"{label}0", "label": label, "label_resolved": True}
    for identity in {native["identity"], *port.get("endpoint_aliases", ())}:
        other = {"category": category, "identity": identity, "label": label, "label_resolved": True}
        if device_internal_verdict(terminal, other) != DEVICE_INTERNAL:
            return None
    return label.casefold()


def _pin_label(pin):
    return str(pin.block.get("label_value") or "").strip() if pin.block.get("label_resolved") else ""


def _sheet_pins(blocks):
    pins = []
    for block in sorted(blocks, key=lambda b: str(b.get("record_id"))):
        termpoints = block.get("termpoints") or []
        if isinstance(termpoints, str):
            termpoints = json.loads(termpoints)
        for index, point in enumerate(termpoints):
            a, b = tuple(point["a"]), tuple(point["b"])
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            pins.append(_Pin((str(block.get("record_id")), index), block, str(point.get("number") or "").strip(),
                             [a, b, mid], CONTACT_TOLERANCE_FACTOR * math.dist(a, b)))
    return pins


def _number_pins(pins, texts):
    """Give each pin the number printed beside it; the TERMPOINT number is often the reverse of the print.

    Texts go to the nearest pin of the sheet first. A choice that could be made either way leaves the number
    unknown. Only a block with no printed number at all falls back to its TERMPOINT numbers.
    """
    numbers = defaultdict(set)
    for pin in pins:
        numbers[pin.key[0]].add(pin.number)
    cells = defaultdict(list)
    for text in texts:
        value = str(text.text or "").strip()
        if _PRINTED.fullmatch(value) and not is_invisible_text(text) and dxf_text_visibility(text) is not False:
            cells[_cell((text.insert_x, text.insert_y))].append(
                ((text.insert_x, text.insert_y), value, str(text.text_id)))
    claims = []
    for position, pin in enumerate(pins):
        mid = pin.points[2]
        reach = _LABEL_REACH * math.dist(*pin.points[:2])
        low, high = _cell((mid[0] - reach, mid[1] - reach)), _cell((mid[0] + reach, mid[1] + reach))
        for i in range(low[0], high[0] + 1):
            for j in range(low[1], high[1] + 1):
                for point, value, text_id in cells.get((i, j), ()):
                    distance = math.dist(mid, point)
                    if distance <= reach and value in numbers[pin.key[0]]:
                        claims.append((distance, pin.key, text_id, value, position, point))
    claims.sort(key=lambda c: c[:3])

    settled, spent, taken, chosen, printed_blocks = set(), set(), set(), {}, set()
    start = 0
    while start < len(claims):
        end = start + 1
        while end < len(claims) and claims[end][0] - claims[start][0] <= _TIE_TOL:
            end += 1
        live = [c for c in claims[start:end]
                if c[4] not in settled and c[2] not in spent and (c[1][0], c[3]) not in taken]
        by_pin, by_text, by_number = defaultdict(set), defaultdict(set), defaultdict(set)
        for c in live:
            by_pin[c[4]].add(c[3])
            by_text[c[2]].add(c[4])
            by_number[c[1][0], c[3]].add(c[4])
        for c in live:
            _, key, text_id, value, position, point = c
            printed_blocks.add(key[0])
            if len(by_pin[position]) > 1 or len(by_text[text_id]) > 1 or len(by_number[key[0], value]) > 1:
                settled.add(position)
                spent.add(text_id)
                taken.add((key[0], value))
            elif position not in settled:
                settled.add(position)
                spent.add(text_id)
                taken.add((key[0], value))
                chosen[position] = (value, point)
        start = end

    by_block = defaultdict(list)
    for position in chosen:
        by_block[pins[position].key[0]].append(position)
    swappable = set()
    for members in by_block.values():
        for index, first in enumerate(members):
            for second in members[index + 1:]:
                p, q, (_, s), (_, t) = pins[first].points[2], pins[second].points[2], chosen[first], chosen[second]
                if abs(math.dist(p, s) + math.dist(q, t) - math.dist(p, t) - math.dist(q, s)) <= _TIE_TOL:
                    swappable.update((first, second))
    for position, pin in enumerate(pins):
        if position in chosen and position not in swappable:
            pin.printed = chosen[position][0]
        pin.used = pin.printed if pin.key[0] in printed_blocks else pin.number or None


def _wire_points(row):
    points = row.get("coordinates") or ()
    if str(row.get("layer") or "").casefold() != "connect" or len(points) != 2:
        return None
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for point in points for v in point[:2]):
        return None
    return [tuple(point[:2]) for point in points]


class _Sheet:
    """The drawn CONNECT net of one sheet, split once into connected components."""

    def __init__(self, ports, wires, blocks, texts, facts):
        self.named = defaultdict(list)
        for port in ports:
            for name in _names(_identity(port, facts)):
                self.named[name].append(port)
        self.wires = sorted((w for w in wires if _wire_points(w)), key=lambda w: (str(w["handle"]), str(w["wire_id"])))
        points = [_wire_points(w) for w in self.wires]
        by_line = {w.get("line_id"): i for i, w in enumerate(self.wires) if w.get("line_id")}
        by_handle = defaultdict(list)
        for index, wire in enumerate(self.wires):
            by_handle[wire["handle"]].append(index)

        self.contacts, on_wire = {}, defaultdict(list)
        for port in sorted(ports, key=lambda p: p["port_id"]):
            found = set()
            for contact in port["wire_contacts"]:
                line_id = contact.get("line_id")
                hits = [by_line[line_id]] if line_id in by_line else [] if line_id else by_handle.get(
                    contact.get("wire_handle"), [])
                for index in hits:
                    found.add(index)
                    on_wire[index].append((port, contact))
                if not hits:
                    found.add(None)
            self.contacts[port["port_id"]] = found

        pins = _sheet_pins(blocks)
        _number_pins(pins, texts)
        size = max([1.0, *(pin.reach for pin in pins)])
        pin_cells = defaultdict(list)
        for pin in pins:
            for point in pin.points:
                pin_cells[_cell(point, size)].append((point, pin))
        ends, bodies = defaultdict(list), defaultdict(list)
        for index, (a, b) in enumerate(points):
            for point in (a, b):
                ends[_cell(point, _JOINT_TOL)].append((point, index))
            for cell in _segment_cells(a, b):
                bodies[cell].append(index)

        parent = list(range(len(points)))

        def find(item):
            while parent[item] != item:
                parent[item] = parent[parent[item]]
                item = parent[item]
            return item

        wire_pins, open_wires = defaultdict(dict), set()
        for index, segment in enumerate(points):
            for side, point in enumerate(segment):
                joined = {other for cell in _around(_cell(point, _JOINT_TOL)) for end, other in ends.get(cell, ())
                          if other != index and math.dist(point, end) <= _JOINT_TOL + 1e-9}
                joined.update(other for other in bodies.get(_cell(point), ())
                              if other != index and _segment_distance(point, *points[other]) <= _BODY_TOL + 1e-9)
                for other in joined:
                    parent[find(other)] = find(index)
                touched = False
                for cell in _around(_cell(point, size)):
                    for target, pin in pin_cells.get(cell, ()):
                        if math.dist(point, target) <= pin.reach + 1e-8:
                            wire_pins[index][pin.key] = pin
                            touched = True
                if not (joined or touched or any(
                        math.dist(point, (c["x"], c["y"])) <= _PORT_TOL if c.get("x") is not None
                        else c.get("wire_side") == side for _, c in on_wire.get(index, ()))):
                    open_wires.add(index)
        self.net_of = [find(index) for index in range(len(points))]
        self.nets = defaultdict(_Net)
        for index, root in enumerate(self.net_of):
            net = self.nets[root]
            net.wires.append(index)
            net.ports.update((port["port_id"], port) for port, _ in on_wire.get(index, ()))
            net.pins.update(wire_pins.get(index, {}))
            net.loose |= index in open_wires

    def walk(self, port):
        """Everything drawn-connected to the port's contacts, or None rather than a partial answer."""
        roots = {self.net_of[i] for i in self.contacts.get(port["port_id"], ()) if i is not None}
        if not roots or sum(len(self.nets[r].wires) for r in roots) > _MAX_WALK:
            return None
        result = _Net()
        for root in sorted(roots):
            net = self.nets[root]
            result.wires += net.wires
            result.ports.update(net.ports)
            result.pins.update(net.pins)
            result.loose |= net.loose
        return result


class _Pairs:
    def __init__(self, relations):
        self.by_id, self.by_name = {}, defaultdict(list)
        for row in relations:
            self.by_id[row["pair_id"]] = row
            left, right = _names(row["left"]), _names(row["right"])
            for names, others in ((left, right), (right, left)):
                for name in names:
                    self.by_name[name].append((str(row["sheet_id"]), str(row["pair_id"]), bool(row["project"]), others))

    def elsewhere(self, name, sheet_id):
        return [entry for member in _names(name) for entry in self.by_name.get(member, ()) if entry[0] != str(sheet_id)]

    def contradicted(self, port, identity, peer=None):
        """A review pair of this port already names a different other end."""
        allowed = _names(peer)
        for relation in port["relations"]:
            row = self.by_id.get(relation.get("id")) if relation.get("class") == "review_only" else None
            if not row:
                continue
            side = relation.get("side")
            others = [row["right" if side == "left" else "left"]] if side else [
                value for value in (row["left"], row["right"]) if not _names(value) & _names(identity)]
            if any(_names(value) and not _names(value) & allowed for value in others):
                return True
        return False


def _reach(port, point):
    return min((math.dist(c[:2], point) for c in port.get("coordinates") or ()), default=math.inf)


def _proven(kind, pair_id, peer, sheet_id):
    return {"class": "project_relation", "kind": kind, "id": pair_id, "status": "pass", "peer": peer,
            "sheet_id": sheet_id}


def _paired_on_sheet(sheet, port, identity, pairs):
    """The nearest passed pair of this sheet that prints this port's name beside this very port."""
    names, found = _names(identity), []
    rivals = [other for name in names for other in sheet.named.get(name, ())
              if other["port_id"] != port["port_id"] and other.get("contact_observed")]
    for name in names:
        for sheet_id, pair_id, project, _ in pairs.by_name.get(name, ()):
            row = pairs.by_id[pair_id]
            if (not project or row.get("status") != "pass" or sheet_id != str(port["sheet_id"])
                    or row.get("file_id") != port["file_id"]):
                continue
            for side, other in (("left", "right"), ("right", "left")):
                point, peer = row.get(f"{side}_xy"), str(row[other] or "").strip()
                if not (point and peer and _names(row[side]) & names):
                    continue
                distance = _reach(port, point)
                if (distance <= _PAIR_REACH
                        and not any(_reach(rival, point) <= distance + _TIE_TOL for rival in rivals)
                        and not pairs.contradicted(port, identity, peer)):
                    found.append((distance, str(pair_id), peer, sheet_id))
    return _proven("paired_on_sheet", *min(found)[1:]) if found else None


def _confirmed_elsewhere(port, identity, pairs):
    """A review pair of this port whose two ends a passed pair on another sheet also names."""
    names, found = _names(identity), []
    for relation in port["relations"]:
        row = pairs.by_id.get(relation.get("id")) if relation.get("class") == "review_only" else None
        if not row:
            continue
        for side, other in (("left", "right"), ("right", "left")):
            peer = str(row[other] or "").strip()
            if relation.get("side") not in (None, "", side) or not (peer and _names(row[side]) & names):
                continue
            matches = [(sheet_id, pair_id, peer) for sheet_id, pair_id, project, others
                       in pairs.elsewhere(peer, port["sheet_id"])
                       if project and others & names and pairs.by_id[pair_id].get("status") == "pass"]
            if matches and not pairs.contradicted(port, identity, peer):
                found += matches
    if not found:
        return None
    sheet_id, pair_id, peer = min(found)
    return _proven("confirmed_elsewhere", pair_id, peer, sheet_id)


def _drawn_pair(port, identity, far_names, pairs):
    """A far end of the drawn net that a passed project pair, on any sheet, joins to this very name."""
    names, found = _names(identity), []
    for peer in far_names:
        for name in _names(peer) - names:
            found += [(sheet_id, pair_id, peer) for sheet_id, pair_id, project, others in pairs.by_name.get(name, ())
                      if project and others & names and pairs.by_id[pair_id].get("status") == "pass"]
    found = [entry for entry in sorted(found) if not pairs.contradicted(port, identity, entry[2])]
    return _proven("drawn_pair", found[0][1], found[0][2], found[0][0]) if found else None


def _bare(port, facts):
    """A ground, or an element drawn without any name: nothing on any sheet could be matched to it."""
    native = _facts_of(port, facts)
    if not native:
        return False
    if native["category"] == _GROUND:
        return True
    return native["category"] in INTERNAL_CATEGORIES and not native["label"] and not _identity(port, facts)


def _internal(sheet, port, native, net):
    wires = [str(sheet.wires[i]["handle"]) for i in net.wires] if net else []
    return {"class": "audit_only", "kind": "device_internal", "device_label": native["label"],
            "id": _stable_id("XDN:", port["file_id"], port["sheet_id"], sorted(wires) or port["port_id"])}


def _decide(sheet, port, pairs, facts, devices):
    """(relation, target wire indexes, recognition note) for one unresolved port, judged on the unchanged rows."""
    own = {i for i in sheet.contacts[port["port_id"]] if i is not None}
    identity, native = _identity(port, facts), _facts_of(port, facts)
    relation = identity and (_paired_on_sheet(sheet, port, identity, pairs)
                             or _confirmed_elsewhere(port, identity, pairs))
    if relation:
        return relation, own, None

    net, note, far_ports, far_pins = sheet.walk(port), None, [], []
    if net is not None:
        insert = port.get("insert_handle")
        far_ports = [other for key, other in net.ports.items()
                     if key != port["port_id"] and (insert is None or other.get("insert_handle") != insert)]
        far_pins = [pin for _, pin in sorted(net.pins.items())
                    if insert is None or pin.block.get("insert_handle") != insert]

    if identity and not far_ports and len(far_pins) == 1:
        [pin] = far_pins
        label = _pin_label(pin)
        if label and label.casefold() not in devices and pin.used:
            peer = f"{label}-{pin.used}"
            if pairs.contradicted(port, identity, peer):
                return None, (), None
            entries = pairs.elsewhere(peer, port["sheet_id"])
            matches = sorted((entry[0], entry[1]) for entry in entries if entry[2] and entry[3] & _names(identity))
            note = {"kind": "native_block_pin", "peer": peer,
                    "status": "corroborated" if matches else "other_partner" if entries else "uncorroborated",
                    "block_handle": pin.block.get("insert_handle"), "block_name": pin.block.get("block_name"),
                    "printed_number": pin.printed, "termpoint_number": pin.number,
                    "number_source": "printed" if pin.printed else "termpoint"}
            if matches:
                sheet_id, pair_id = matches[0]
                return _proven("native_block_pin", pair_id, peer, sheet_id), own if net.loose else net.wires, note

    if identity and net is not None:
        far_names = [name for name in (_identity(other, facts) for other in far_ports) if name]
        far_names += [f"{_pin_label(pin)}-{pin.used}" for pin in far_pins if _pin_label(pin) and pin.used]
        relation = _drawn_pair(port, identity, far_names, pairs)
        if relation:
            closed = not net.loose and len(far_ports) + len(far_pins) == 1
            return relation, net.wires if closed else own, note if note and note["status"] == "other_partner" else None

    owner = _port_owner(port, facts, devices)
    one_device = False
    if net is not None:
        far_owners = [_port_owner(other, facts, devices) for other in far_ports] + [
            _pin_label(pin).casefold() for pin in far_pins]
        one_device = bool(owner and far_owners) and all(value == owner for value in far_owners)
        if (one_device and native["category"] == DEVICE_CATEGORY
                and (far_pins or any((_facts_of(p, facts) or {}).get("category") in INTERNAL_CATEGORIES
                                     for p in (port, *far_ports)))
                and len(net.wires) < _MAX_INTERNAL_WIRES and not net.loose
                and not any(p["coverage_status"] == "project_relation" for p in net.ports.values())
                and not pairs.contradicted(port, identity)):
            return _internal(sheet, port, native, net), net.wires, note
    # An element labelled with its device sits inside it, whatever its wire does; the wire needs a closed net.
    if owner and native["category"] in INTERNAL_CATEGORIES and not pairs.contradicted(port, identity):
        return _internal(sheet, port, native, net), net.wires if one_device and not net.loose else (), note

    # A device terminal has one outer side: once that is paired, the other side of the same symbol leads inside.
    if (native and native["category"] == DEVICE_CATEGORY and identity and port.get("insert_handle")
            and (net is not None or not own)  # own wires without a net: too large to judge
            and any(other.get("insert_handle") == port["insert_handle"] and other["coverage_status"] == "project_relation"
                    and other["port_id"] != port["port_id"] for name in _names(identity) for other in sheet.named[name])
            and not any(fact and (fact["category"] == _TERMINAL or fact["category"] == DEVICE_CATEGORY
                                  and fact["label"].casefold() != native["label"].casefold())
                        for fact in (_facts_of(other, facts) for other in far_ports))
            and all(_pin_label(pin).casefold() in ("", native["label"].casefold()) for pin in far_pins)
            and not pairs.contradicted(port, identity)):
        return _internal(sheet, port, native, net), (), note

    unnamed = _bare(port, facts) or bool(
        identity and net is not None and not net.loose and far_ports and not far_pins
        and all(_bare(other, facts) for other in far_ports))
    if unnamed and not (identity and pairs.contradicted(port, identity)):
        relation = {"class": "audit_only", "kind": "unnamed_equipment",
                    "id": _stable_id("XUE:", port["file_id"], port["sheet_id"], port["port_id"])}
        return relation, own, note

    if (net is not None and native and native["category"] == DEVICE_CATEGORY and identity
            and set(net.ports) == {port["port_id"]}
            and not net.pins and len(net.wires) == 1 and sheet.contacts[port["port_id"]] == set(net.wires)
            and math.dist(*_wire_points(sheet.wires[net.wires[0]])) <= _STUB_FACTOR * native["length"]
            and not pairs.elsewhere(identity, port["sheet_id"]) and not pairs.contradicted(port, identity)):
        relation = {"class": "audit_only", "kind": "no_external_connection",
                    "id": _stable_id("XNE:", port["file_id"], port["sheet_id"], port["port_id"])}
        return relation, net.wires, None
    return None, (), note


def _resolve(row, relation, classify, reason):
    if relation not in row["relations"]:
        row["relations"].append(dict(relation))
    row["coverage_status"] = classify({r["class"] for r in row["relations"]}, connected=True)
    if row["coverage_status"] != "connected_unresolved":
        row["reason_codes"] = [code for code in row["reason_codes"] if code != reason]


def recognize_native_blocks(ports, wires, *, superworks, texts, relations) -> dict:
    """Apply the rules to the unresolved port and wire rows, in place.

    relations: {pair_id, sheet_id, left, right, status, project} of every non-discard pair; ``project`` marks
    the production project relations. ``file_id``, ``left_xy`` and ``right_xy`` (where the two names are printed)
    are needed by ``paired_on_sheet`` only. Returns the device-internal ids (excluded from the coverage denominator)
    and counts for the summary.
    """
    from dwg_audit.audit.physical_coverage import _classification

    scope = lambda row: (row["file_id"], row["sheet_id"])
    todo = sorted((p for p in ports if p["coverage_status"] in _UNRESOLVED), key=lambda p: (scope(p), p["port_id"]))
    scopes = {scope(p) for p in todo}
    sheet_ports, sheet_wires, blocks, sheet_texts = (defaultdict(list) for _ in range(4))
    for port in ports:
        sheet_ports[scope(port)].append(port)
    for wire in wires:
        sheet_wires[scope(wire)].append(wire)
    for block in getattr(superworks, "unregistered_symb2", ()):
        blocks[block.get("file_id"), block.get("sheet_id")].append(block)
    for text in texts:
        sheet_texts[text.file_id, text.sheet_id].append(text)

    facts, devices = _sw_index(superworks)
    pairs = _Pairs(relations)
    sheets = {key: _Sheet(sheet_ports[key], sheet_wires[key], blocks[key], sheet_texts[key], facts)
              for key in scopes}
    decisions = []
    for port in todo:
        sheet = sheets[scope(port)]
        relation, targets, note = _decide(sheet, port, pairs, facts, devices.get(port["file_id"], set()))
        targets = [sheet.wires[i] for i in sorted(targets) if sheet.wires[i]["coverage_status"] in _UNRESOLVED]
        if relation or note:
            decisions.append((port, relation, targets, note))

    counts = {kind: Counter() for kind in (
        "paired_on_sheet", "confirmed_elsewhere", "native_block_pin", "drawn_pair", "device_internal",
        "unnamed_equipment",
        "no_external_connection")}
    internal_ids, changed = set(), {}
    for port, relation, targets, note in decisions:
        if note:
            port["recognition"] = note
            counts[note["kind"]][note["status"]] += 1
        if not relation:
            continue
        kind = relation["kind"]
        _resolve(port, relation, _classification, "no_production_relation_for_contact")
        counts[kind]["ports"] += 1
        if kind == "device_internal":
            internal_ids.add(relation["id"])
        for wire in targets:
            counts[kind]["wires"] += wire["wire_id"] not in changed
            _resolve(wire, relation, _classification, "no_production_relation_for_wire")
            changed[wire["wire_id"]] = wire
    for wire in changed.values():
        wire["relations"].sort(key=lambda r: (str(r.get("kind")), str(r.get("id"))))
    for port in ports:
        for contact in port["wire_contacts"]:
            if contact.get("wire_id") in changed:
                contact["wire_coverage_status"] = changed[contact["wire_id"]]["coverage_status"]
    return {"internal_ids": internal_ids,
            "counts": {kind: dict(sorted(values.items())) for kind, values in counts.items()}}
