"""What the port-reading network sees of a port: nearby texts, the symbol it belongs to, wires and other ports.

Everything here comes from the drawing alone. Block names, handles, XDATA and CAD records are never features;
handles only group the primitives and ports of one symbol. Training (``tools/port_reader``) and recognition
(``port_reader``) both build their inputs here, so the two cannot drift apart.
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict

import numpy as np

TEXTS, FAR_DEVICES, NEIGHBOURS = 20, 10, 8  # nearest texts, further device labels, other ports
# Columns of a candidate text: 0:2 offset from the port, 2:4 from the symbol centre (both log), 4:12 box and
# clipped offsets, then distance, the column below, height, rotated, repeat count, far-device flag and patterns.
POSITION_COLUMNS = slice(0, 12)
FROM_PORT, FROM_CENTRE, CLOSER_PORT = slice(0, 2), slice(2, 4), 13
PATTERN_FEATURES = 10
TEXT_FEATURES, PORT_FEATURES, NEIGHBOUR_FEATURES = 28, 18, 12
# Pattern columns: the positions of PATTERNS below, then CJK, has-space and length.
DEVICE_PATTERN, NAME_PATTERNS = 2, (1, 3, 4)  # 3-4 digit number or full name; [1:] full names

DEVICE_LABEL = re.compile(r"^(?:\d+-)*\d*n$")
PATTERNS = [re.compile(pattern) for pattern in (
    r"^\d{1,2}$", r"^\d{3,4}$", DEVICE_LABEL.pattern, r"^(?:\d+-)*\d*n.*\d",
    r"^[\d-]*[a-z][a-z'\d-]*\d+(?:~\d+)?$", r"^[\d-]*[a-z']+\d*-\d+$", r"^[a-z'+\-]{1,4}$")]


def strip_markers(value):
    return re.sub(r"^[@&*\s]+|[@&*\s]+$", "", str(value or ""))


def normalize_name(value):
    return re.sub(r"(?<=[a-z])-(?=\d)", "", strip_markers(str(value or "").casefold()))


def text_patterns(value):
    name = normalize_name(value)
    return [float(bool(pattern.match(name))) for pattern in PATTERNS] + [
        float(bool(re.search("[\u4e00-\u9fff]", name))), float(" " in name.strip()), min(len(name), 16) / 8]


def _text_box(text):
    geometry = getattr(text, "text_geometry_json", None)
    if isinstance(geometry, str) and geometry:
        geometry = json.loads(geometry)
    if isinstance(geometry, dict) and geometry.get("corners"):
        return [*np.min(geometry["corners"], 0), *np.max(geometry["corners"], 0)]
    return [text.bbox_min_x, text.bbox_min_y, text.bbox_max_x, text.bbox_max_y]


def readable_text(text):
    return text.dxf_visible is not False and bool(str(text.text or "").strip())


def drawn_primitive(item):
    return bool(item.visible and item.layout_name == "Model" and item.bbox_min_x is not None)


def _log_scale(value):
    return np.sign(value) * np.log1p(np.abs(value)) / 2


class SheetDrawing:
    """Everything the features of one sheet are computed from.

    ``ports`` are ``(points, insert key)`` pairs, ``primitives`` drawn model primitives and ``wires`` pairs of points.
    """

    def __init__(self, ports, texts, primitives, wires):
        self.texts = texts
        self.boxes = np.array([_text_box(text) for text in texts], float)
        self.centres = (self.boxes[:, :2] + self.boxes[:, 2:]) / 2
        self.heights = np.array([text.height or 2.5 for text in texts], float)
        self.names = [normalize_name(text.text) for text in texts]
        self.patterns = np.array([text_patterns(text.text) for text in texts])
        repeats = Counter(self.names)
        self.repeats = np.array([min(repeats[name], 20) for name in self.names]) / 20
        numbered = [height for height, name in zip(self.heights, self.names) if re.search(r"\d", name)]
        self.unit = unit = float(np.median(numbered)) if numbered else 2.5  # the sheet's usual text height

        symbols, frame = defaultdict(list), []
        for item in primitives:
            box = (item.bbox_min_x, item.bbox_min_y, item.bbox_max_x, item.bbox_max_y)
            for key in {str(item.parent_handle or ""),
                        str(item.nested_path or "").strip("/").split("/")[0]} - {""}:
                symbols[key].append((item.primitive_kind, box))
            sides = box[2] - box[0], box[3] - box[1]
            if item.layer.upper() != "CONNECT" and max(sides) > 12 * unit and min(sides) < .1:
                frame.append(box)
        self.frame = np.array(frame) if frame else np.zeros((0, 4))
        self.wires = np.array(wires).reshape(-1, 4) if len(wires) else np.zeros((0, 4))

        self.points = np.array([np.mean([q[:2] for q in points], 0) for points, _ in ports])
        self.inserts = [insert for _, insert in ports]
        members = defaultdict(list)
        for index, insert in enumerate(self.inserts):
            members[insert].append(index)
        self.shapes = {insert: self._shape(symbols.get(str(insert), []), indexes)
                       for insert, indexes in members.items()}

    def _shape(self, primitives, port_indexes):
        """(centre, shape features) of one symbol; without primitives its ports give the extent."""
        kinds = Counter(kind for kind, _ in primitives)
        points = self.points[port_indexes]
        boxes = np.array([box for _, box in primitives]) if primitives else np.array(
            [[*points.min(0), *points.max(0)]])
        low, high = boxes[:, :2].min(0), boxes[:, 2:].max(0)
        count = lambda word: sum(number for kind, number in kinds.items() if word in str(kind).lower())
        features = np.array([
            *np.clip((high - low) / self.unit, 0, 30) / 5, np.log1p(count("line")) / 3,
            np.log1p(count("circle")) / 2, np.log1p(count("arc")) / 2, np.log1p(len(primitives)) / 4,
            np.log1p(len(port_indexes)) / 3, float(not primitives)])
        return (low + high) / 2, features

    def candidates(self, index):
        """Indexes and features of the texts a port may be named by."""
        unit, point, centre = self.unit, self.points[index], self.shapes[self.inserts[index]][0]
        gap = np.maximum(np.maximum(self.boxes[:, :2] - point, point - self.boxes[:, 2:]), 0)
        distance = np.hypot(*gap.T)
        nearest = np.argsort(distance, kind="stable")[:TEXTS]
        near = set(nearest.tolist())
        far_devices = [z for z in np.argsort(np.hypot(*(self.centres - point).T)).tolist()
                       if self.patterns[z, DEVICE_PATTERN] and z not in near][:FAR_DEVICES]
        chosen = np.array([*nearest, *far_devices], int)

        from_port = (self.centres[chosen] - point) / unit
        from_centre = (self.centres[chosen] - centre) / unit
        box = (self.boxes[chosen] - np.tile(point, 2)) / unit
        others, own = np.arange(len(self.points)) != index, self.points
        closest_other = np.array([
            np.min(np.where(others, np.maximum(np.abs(own[:, 0] - self.centres[z, 0]),
                                               np.abs(own[:, 1] - self.centres[z, 1])), 1e9))
            if len(self.points) > 1 else 1e9 for z in chosen])
        mine = np.maximum(np.abs(point[0] - self.centres[chosen, 0]), np.abs(point[1] - self.centres[chosen, 1]))
        rotated = np.abs(np.array([self.texts[z].rotation_deg or 0 for z in chosen])) % 180 > 45
        features = np.concatenate([
            _log_scale(from_port), _log_scale(from_centre), _log_scale(box),
            np.clip(from_port, -6, 6) / 3, np.clip(from_centre, -6, 6) / 3,
            _log_scale(distance[chosen] / unit)[:, None],
            np.clip((closest_other - mine) / unit, -4, 4)[:, None] / 2,
            (self.heights[chosen] / unit)[:, None].clip(0, 3),
            rotated[:, None].astype(float), self.repeats[chosen][:, None],
            np.array([z not in near for z in chosen.tolist()], float)[:, None], self.patterns[chosen]], 1)
        return chosen, features

    def port_features(self, index):
        """Symbol shape, place on the symbol, wire directions and distances to the frame lines."""
        unit, point = self.unit, self.points[index]
        centre, shape = self.shapes[self.inserts[index]]
        directions = np.zeros(4)  # right, left, up, down
        if len(self.wires):
            for start, end in ((self.wires[:, :2], self.wires[:, 2:]), (self.wires[:, 2:], self.wires[:, :2])):
                touching = np.hypot(*(start - point).T) < .35 * unit
                for v in (end - start)[touching]:
                    directions[(0 if v[0] > 0 else 1) if abs(v[0]) >= abs(v[1]) else (2 if v[1] > 0 else 3)] = 1
        frame = np.full(4, 3.)
        lines = self.frame
        if len(lines):
            upright = lines[(lines[:, 2] - lines[:, 0] < .1) & (lines[:, 1] <= point[1])
                            & (lines[:, 3] >= point[1]), 0] - point[0]
            level = lines[(lines[:, 3] - lines[:, 1] < .1) & (lines[:, 0] <= point[0])
                          & (lines[:, 2] >= point[0]), 1] - point[1]
            for side, gaps in enumerate((upright[upright > 0], -upright[upright <= 0],
                                         level[level > 0], -level[level <= 0])):
                if len(gaps):
                    frame[side] = min(3, np.log1p(gaps.min() / unit) / 1.5)
        return np.concatenate([shape, np.clip((point - centre) / unit, -5, 5) / 2, directions, frame])

    def neighbour_features(self, index):
        point = self.points[index]
        closest = np.argsort(np.hypot(*(self.points - point).T))[:40]
        others = [z for z in closest if self.inserts[z] != self.inserts[index]][:NEIGHBOURS]
        if not others:
            return np.zeros((0, NEIGHBOUR_FEATURES))
        return np.array([[*_log_scale((self.points[z] - point) / self.unit),
                          *(np.abs(self.points[z] - point) < .1 * self.unit),
                          *self.shapes[self.inserts[z]][1]] for z in others])


def padded_inputs(texts, ports, neighbours):
    """The network inputs of several ports: candidate texts, port and neighbours, with their masks."""
    count, width = len(texts), TEXTS + FAR_DEVICES
    f, mk = np.zeros((count, width, TEXT_FEATURES), np.float32), np.zeros((count, width), bool)
    n, nk = np.zeros((count, NEIGHBOURS, NEIGHBOUR_FEATURES), np.float32), np.zeros((count, NEIGHBOURS), bool)
    for row in range(count):
        f[row, :len(texts[row])], mk[row, :len(texts[row])] = texts[row], True
        n[row, :len(neighbours[row])], nk[row, :len(neighbours[row])] = neighbours[row], True
    return dict(f=f, mk=mk, p=np.array(ports, np.float32).reshape(count, PORT_FEATURES), n=n, nk=nk)
