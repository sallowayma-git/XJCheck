"""Read the names at drawn wire ends with a small network, on sheets that carry no CAD connection records.

The rule engines name a wire end from CAD records or from layouts they know. Where neither applies, the network
picks the printed name and the device label that belong to the wire end and says how sure it is. A wire net whose
ends are all read with high confidence and carry exactly two names becomes a pair; less confidence is enough where
an engine's uncertain pair already names the same ends. Anything less stays silent:
an uncertain reading is never a finding, and a reading never contradicts a pair an engine has passed. A pair an
engine left for review gives way to the reading that completes it.
"""
from __future__ import annotations

import base64
import hashlib
import math
import re
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache

import numpy as np

from dwg_audit.audit.port_features import (
    DEVICE_LABEL, SheetDrawing, drawn_primitive, normalize_name, padded_inputs, readable_text, strip_markers,
)
from dwg_audit.domain.models import LineGroup, Pair, is_invisible_text

MIN_CONFIDENCE = .98
AGREED_CONFIDENCE = .5  # enough when an engine's uncertain pair on the same wire names the same two ends
SOURCE = "port_reader"
TERMINAL_KINDS = (0, 1)  # terminal strip and device terminals; the other kinds are never paired
_JOIN, _SYMBOL_REACH = .1, .8  # drawing units: wires that touch, and a symbol drawn at a wire end
_BATCH, _HEADS = 1024, 4

_TERMINAL = re.compile(r"^(?:\d+-)*\d*[a-z][a-z'\d]*(?:-\d+)*$")
_PIN = re.compile(r"^[a-z]?\d{1,4}[a-z]?$|^\d{0,2}x\d{1,3}$|^[a-z]{1,2}\d{0,3}$")
_NEEDS_PIN = re.compile(r"lp\d*$")  # a link strip has two pins; its bare label does not say which
_NO_DEVICE = re.compile(r"^[a-z]\d{1,2}$|^\d*x\d+$")  # a pin or connector row whose device was not read


class PortReaderNetwork:
    """The trained transformer, evaluated with numpy (``tools/port_reader/model.py`` is the training twin)."""

    def __init__(self, weights, version=""):
        self.version = version
        self.weights = {name: np.asarray(value, np.float32) for name, value in weights.items()}
        self.layers = len({name.split(".")[2] for name in weights if name.startswith("encoder.layers.")})

    def _linear(self, name, x):
        return x @ self.weights[f"{name}.weight"].T + self.weights[f"{name}.bias"]

    def _norm(self, name, x):
        centred = x - x.mean(-1, keepdims=True)
        scale = np.sqrt((centred ** 2).mean(-1, keepdims=True) + 1e-5)
        return centred / scale * self.weights[f"{name}.weight"] + self.weights[f"{name}.bias"]

    def _attention(self, name, x, mask):
        batch, length, width = x.shape
        projected = x @ self.weights[f"{name}.in_proj_weight"].T + self.weights[f"{name}.in_proj_bias"]
        split = projected.reshape(batch, length, 3, _HEADS, width // _HEADS).transpose(2, 0, 3, 1, 4)
        query, key, value = split
        scores = query @ key.transpose(0, 1, 3, 2) / math.sqrt(width // _HEADS)
        attended = _softmax(np.where(mask[:, None, None], scores, -np.inf)) @ value
        return self._linear(f"{name}.out_proj", attended.transpose(0, 2, 1, 3).reshape(batch, length, width))

    def logits(self, f, mk, p, n, nk):
        x = np.concatenate([self._linear("port", p)[:, None], self._linear("text", f), self._linear("neighbour", n)], 1)
        mask = np.concatenate([np.ones_like(mk[:, :1]), mk, nk], 1)
        for index in range(self.layers):
            layer = f"encoder.layers.{index}"
            x = x + self._attention(f"{layer}.self_attn", self._norm(f"{layer}.norm1", x), mask)
            hidden = np.maximum(self._linear(f"{layer}.linear1", self._norm(f"{layer}.norm2", x)), 0)
            x = x + self._linear(f"{layer}.linear2", hidden)
        summary, candidates = x[:, 0], x[:, 1:1 + f.shape[1]]
        absent = self._linear("absent", summary)
        choose = lambda head, none: np.concatenate(
            [np.where(mk, self._linear(head, candidates)[..., 0], -1e4), none[:, None]], 1)
        return choose("name", absent[:, 0]), choose("owner", absent[:, 1]), self._linear("kind", summary)

    def read(self, inputs):
        """Name, owner and kind probabilities; the last name and owner slot means "none"."""
        parts = [[_softmax(head) for head in self.logits(**{k: v[start:start + _BATCH] for k, v in inputs.items()})]
                 for start in range(0, len(inputs["p"]), _BATCH)]
        return [np.concatenate([part[head] for part in parts]) for head in range(3)]


def _softmax(x):
    e = np.exp(x - x.max(-1, keepdims=True))
    return e / e.sum(-1, keepdims=True)


def encode_weights(weights):
    """(shapes, base85 text, SHA256) of a network, stored in half precision."""
    shapes = [(name, tuple(np.shape(value))) for name, value in weights.items()]
    raw = b"".join(np.asarray(value).astype("<f2").tobytes() for value in weights.values())
    return shapes, base64.b85encode(zlib.compress(raw, 9)).decode(), hashlib.sha256(raw).hexdigest()


def decode_weights(shapes, data, checksum):
    raw = zlib.decompress(base64.b85decode(data))
    if hashlib.sha256(raw).hexdigest() != checksum:
        raise ValueError("Port reader weights do not match their checksum")
    values, weights, start = np.frombuffer(raw, "<f2"), {}, 0
    for name, shape in shapes:
        weights[name] = values[start:start + math.prod(shape)].reshape(shape)
        start += math.prod(shape)
    if start != len(values) or not np.isfinite(values).all():
        raise ValueError("Invalid port reader weights")
    return weights


@lru_cache(maxsize=1)
def bundled_network():
    from dwg_audit._port_reader_weights import DATA, SHA256, SHAPES, VERSION

    return PortReaderNetwork(decode_weights(SHAPES, DATA, SHA256), VERSION)


def compose_identity(name, owner):
    """The endpoint identity printed as ``name`` with device label ``owner``, or None when it is incomplete."""
    name, owner = strip_markers(name), strip_markers(owner)
    plain, label = normalize_name(name), normalize_name(owner)
    if not plain or "~" in plain or re.search(r"[\u4e00-\u9fff\s]", plain):
        return None
    if label and not plain.startswith(label):
        if not _PIN.match(plain):
            return None
        if DEVICE_LABEL.match(label):
            return owner + name
        return f"{owner}-{name}" if _TERMINAL.match(label) and not _NO_DEVICE.match(label) else None
    if (not _TERMINAL.match(plain) or not re.search(r"\d", plain) or DEVICE_LABEL.match(plain)
            or _NEEDS_PIN.search(plain) or _NO_DEVICE.match(plain)):
        return None
    return name


@dataclass(slots=True)
class WireEnd:
    line: object
    side: int
    point: tuple[float, float]
    net: int
    insert: str | None
    identity: str | None = None
    confidence: float = 0.0
    strip_terminal: bool = False
    name_text: object = None
    owner_text: object = None


def _wire_lines(lines, line_groups):
    """The drawn wires of one sheet: its lines on the CONNECT layer.

    Without that layer, the layer most grouped wire lines are on; layer 0 also holds frames and tables, so there
    only the grouped lines themselves count.
    """
    drawn = [line for line in lines if line.dxf_visible is not False and not line.source_block_name
             and all(math.isfinite(v) for v in (line.start_x, line.start_y, line.end_x, line.end_y))]
    wires = [line for line in drawn if line.layer.casefold() == "connect"]
    if not wires:
        grouped = {line_id for group in line_groups for line_id in group.member_line_ids}
        drawn = [line for line in drawn if line.source_entity_type.upper() == "LINE"]
        layers = Counter(line.layer for line in drawn if line.line_id in grouped)
        layer = max(sorted(layers), key=layers.get) if layers else "0"
        wires = [line for line in drawn if (line.layer == layer if layer != "0" else line.line_id in grouped)]
    return sorted(wires, key=lambda line: line.line_id)


def _wire_ends(lines, primitives):
    """The free ends of the drawn wires, each with its net and the symbol drawn there; and the net of each line."""
    points = np.array([[[line.start_x, line.start_y], [line.end_x, line.end_y]] for line in lines])
    parent = list(range(len(lines)))

    def root(x):
        while parent[x] != x:
            parent[x] = x = parent[parent[x]]
        return x

    boxes, keys = [], []
    for item in primitives:
        key = str(item.parent_handle or "") or str(item.nested_path or "").strip("/").split("/")[0]
        if key and item.layer.upper() != "CONNECT":
            boxes.append((item.bbox_min_x, item.bbox_min_y, item.bbox_max_x, item.bbox_max_y))
            keys.append(key)
    boxes = np.array(boxes).reshape(-1, 4)

    start, vector = points[:, 0], points[:, 1] - points[:, 0]
    squared = (vector ** 2).sum(1).clip(1e-9)
    free = []
    for index in range(len(lines)):
        for side in (0, 1):
            point = points[index, side]
            along = (((point - start) * vector).sum(1) / squared).clip(0, 1)
            touching = np.flatnonzero(np.hypot(*(start + along[:, None] * vector - point).T) < _JOIN)
            touching = touching[touching != index]
            for other in touching.tolist():
                parent[root(other)] = root(index)
            if len(touching):
                continue
            insert = None
            if len(boxes):
                gap = np.maximum(np.maximum(boxes[:, :2] - point, point - boxes[:, 2:]), 0)
                distance = np.hypot(*gap.T)
                nearest = int(distance.argmin())
                insert = keys[nearest] if distance[nearest] < _SYMBOL_REACH else None
            free.append((index, side, insert))
    ends = [WireEnd(lines[index], side, tuple(points[index, side].tolist()), root(index), insert)
            for index, side, insert in free]
    return ends, [root(index) for index in range(len(lines))]


def _best_text(probabilities, chosen, names):
    """(text index or None, confidence) of the likeliest name; equal texts are one name printed more than once."""
    total = defaultdict(float)
    for slot, text in enumerate(chosen):
        total[names[text]] += float(probabilities[slot])
    none = float(probabilities[-1])
    best = max(total, key=total.get, default=None)
    if best is None or none >= total[best]:
        return None, none
    slot = max((slot for slot, text in enumerate(chosen) if names[text] == best), key=lambda slot: probabilities[slot])
    return int(chosen[slot]), total[best]


def _read_ends(network, ends, texts, primitives, lines):
    """Fill in what the network reads at each wire end."""
    sheet = SheetDrawing([([end.point], end.insert or f"end-{index}") for index, end in enumerate(ends)],
                         texts, primitives, [[(l.start_x, l.start_y), (l.end_x, l.end_y)] for l in lines])
    candidates = [sheet.candidates(index) for index in range(len(ends))]
    names, owners, kinds = network.read(padded_inputs(
        [features for _, features in candidates], [sheet.port_features(index) for index in range(len(ends))],
        [sheet.neighbour_features(index) for index in range(len(ends))]))
    for index, (end, (chosen, _)) in enumerate(zip(ends, candidates)):
        name, name_confidence = _best_text(names[index], chosen, sheet.names)
        owner, owner_confidence = _best_text(owners[index], chosen, sheet.names)
        end.name_text, end.owner_text = (None if text is None else texts[text] for text in (name, owner))
        if end.name_text is None or is_invisible_text(end.name_text):
            continue
        end.identity = compose_identity(end.name_text.text, end.owner_text.text if end.owner_text else "")
        end.confidence = min(name_confidence, owner_confidence, float(kinds[index, list(TERMINAL_KINDS)].sum()))
        end.strip_terminal = end.owner_text is None and bool(kinds[index, 0] > kinds[index, 1])


def _two_named_ends(ends):
    """One end for each of the two names of a net, or None when the net does not read as one connection."""
    named = {}
    for end in ends:
        if not end.identity or end.confidence < AGREED_CONFIDENCE:
            return None
        named.setdefault(normalize_name(end.identity), end)
    if len(named) != 2:
        return None
    first, second = named
    if first.endswith(second) or second.endswith(first):  # one terminal, read once with its device and once without
        return None
    return sorted(named.values(), key=lambda end: (end.point, end.line.line_id))


def _contact(end, scope):
    owner = end.insert or end.line.handle
    return {"physical_key": [*scope, owner, f"{end.line.handle}:{end.side}"], "lead_handle": end.line.handle,
            "role": "read_wire_end"}


def _pair(scope, page, left, right, confidence, lines, network):
    file_id, sheet_id = scope
    # The left end's wire goes first and the right end's last: coverage reads the contacts from there.
    ordered = [left.line, *(l for l in lines if l is not left.line and l is not right.line)]
    if right.line is not left.line:
        ordered.append(right.line)
    handles = ",".join(line.handle for line in ordered)
    key = hashlib.sha256(f"{file_id}:{sheet_id}:{SOURCE}:{handles}".encode()).hexdigest()[:16]
    group = LineGroup(f"GPR{key}", sheet_id, file_id, *left.point, *right.point,
                      sum(line.length for line in ordered), 1.0, [line.line_id for line in ordered],
                      sorted({line.layer for line in ordered}), "polyline")
    kind = "wire_component_mapping"
    if left.strip_terminal and right.strip_terminal:
        # Two terminals of one strip are a jumper along it, not two connections that compete for a terminal.
        strips = [re.sub(r"\d+$", "", normalize_name(end.identity)) for end in (left, right)]
        kind = "bridge_mapping" if strips[0] == strips[1] else "ordinary_pair"
    reading = lambda end: {
        "value": end.identity, "confidence": round(end.confidence, 4), "name_text_id": end.name_text.text_id,
        "owner_text_id": end.owner_text.text_id if end.owner_text else None}
    evidence = {
        "source": SOURCE, "pair_kind": kind, "ordinary_pair_eligible": kind == "ordinary_pair",
        "electrical_union_eligible": False, "sheet_order": page.sheet_order,
        "network_reading": {"version": network.version, "confidence": round(confidence, 4),
                            "left": reading(left), "right": reading(right)},
        "wire_path": {
            "segments": [{"line_id": line.line_id, "handle": line.handle, "layer": line.layer,
                          "start": [line.start_x, line.start_y], "end": [line.end_x, line.end_y]} for line in ordered],
            "start_contact": _contact(left, scope), "end_contact": _contact(right, scope)}}
    if kind == "bridge_mapping":
        evidence.update(semantic_kind="terminal_bridge_mapping", bridge_mapping_kind="drawn_same_strip_jumper")
    elif kind == "ordinary_pair":
        # The wire uses one side of each terminal and the reading does not say which one.
        evidence["terminal_side_unverified"] = True
    pair = Pair(
        f"PPR{key}", group.line_group_id, sheet_id, file_id, None, left.identity, right.identity, confidence, "pass",
        "The network read both ends of this wire from the names printed beside them.", confidence_bucket="high",
        evidence=evidence, left_text_id=left.name_text.text_id, right_text_id=right.name_text.text_id,
        left_coord_x=left.point[0], left_coord_y=left.point[1], right_coord_x=right.point[0],
        right_coord_y=right.point[1], pair_key=f"{left.identity}->{right.identity}", pair_kind=kind)
    return group, pair


def _claims(pairs, line_groups):
    """What the engines settled or left open: passed pairs by their names, their wire lines, and pairs in review."""
    members = {(group.sheet_id, group.line_group_id): group.member_line_ids for group in line_groups}
    known, settled, open_pairs = defaultdict(dict), set(), defaultdict(list)
    for pair in pairs:
        evidence = pair.evidence or {}
        if pair.status not in ("pass", "review") or evidence.get("ordinary_pair_shadow_only"):
            continue
        line_ids = {*members.get((pair.sheet_id, pair.line_group_id), ()), *(evidence.get("supporting_line_ids") or ())}
        if pair.status == "review":
            for line_id in line_ids:
                open_pairs[line_id].append(pair)
        elif pair.left_value and pair.right_value:
            names = frozenset(normalize_name(value) for value in (pair.left_value, pair.right_value))
            known[pair.file_id, pair.sheet_id].setdefault(names, pair.pair_id)
            settled |= line_ids
    return known, settled, open_pairs


def _completes(pair, sides):
    """Whether a reading names the same two ends as an uncertain pair, or fills in what that pair misses."""
    from dwg_audit.audit.superworks_extractor import _identities_agree

    agree = lambda end, value: not value or _identities_agree(end.identity, value)
    first, second = sides
    return bool(pair.left_value or pair.right_value) and (
        (agree(first, pair.left_value) and agree(second, pair.right_value))
        or (agree(second, pair.left_value) and agree(first, pair.right_value)))


def read_unrecorded_sheets(pages, texts, lines, primitives, superworks, line_groups, pairs, network=None):
    """Append the pairs the network reads on sheets without CAD connection records; returns their number."""
    recorded = {(port.file_id, port.sheet_id) for port in getattr(superworks, "ports", ())}
    scopes = {(page.file_id, page.sheet_id): page for page in pages
              if (page.file_id, page.sheet_id) not in recorded}
    sheet_lines, sheet_groups, sheet_texts, sheet_primitives = (defaultdict(list) for _ in range(4))
    for items, by_scope in ((lines, sheet_lines), (line_groups, sheet_groups)):
        for item in items:
            if (item.file_id, item.sheet_id) in scopes:
                by_scope[item.file_id, item.sheet_id].append(item)
    sheet_wires = {scope: wires for scope, items in sheet_lines.items()
                   if (wires := _wire_lines(items, sheet_groups[scope]))}
    if not sheet_wires:
        return 0
    for text in texts:
        if (text.file_id, text.sheet_id) in sheet_wires and readable_text(text):
            sheet_texts[text.file_id, text.sheet_id].append(text)
    wire_handles = {scope: {line.handle for line in wires} for scope, wires in sheet_wires.items()}
    for item in primitives:
        scope = item.file_id, item.sheet_id
        if scope in sheet_wires and drawn_primitive(item) and item.entity_handle not in wire_handles[scope]:
            sheet_primitives[scope].append(item)
    network = network or bundled_network()
    known, settled, open_pairs = _claims(pairs, line_groups)
    added = 0
    for scope in sorted(sheet_texts):
        wires = sheet_wires[scope]
        ends, nets = _wire_ends(wires, sheet_primitives[scope])
        if not ends:
            continue
        _read_ends(network, ends, sheet_texts[scope], sheet_primitives[scope], wires)
        net_ends, net_lines = defaultdict(list), defaultdict(list)
        for end in ends:
            net_ends[end.net].append(end)
        for line, net in zip(wires, nets):
            net_lines[net].append(line)
        for net, members in net_ends.items():
            sides = _two_named_ends(members)
            if sides is None:
                continue
            uncertain = {id(old): old for line in net_lines[net] for old in open_pairs.get(line.line_id, ())}
            completed = [old for old in uncertain.values() if _completes(old, sides)]
            confidence = min(end.confidence for end in members)
            if confidence < MIN_CONFIDENCE and not any(old.left_value and old.right_value for old in completed):
                continue
            names = frozenset(normalize_name(end.identity) for end in sides)
            pair_id = known[scope].get(names)
            if pair_id is None:
                if any(line.line_id in settled for line in net_lines[net]):
                    continue
                group, pair = _pair(scope, scopes[scope], *sides, confidence, net_lines[net], network)
                line_groups.append(group)
                pairs.append(pair)
                pair_id = known[scope][names] = pair.pair_id
                added += 1
            for old in completed:
                old.status = "discard"
                old.rationale = f"The port reader named both ends of this wire: {pair_id}"
                old.evidence = {**(old.evidence or {}), "superseded_by": pair_id}
    return added
