"""Predict which registered physical marker a directed lead approaches.

The scorer sees the departure point, a *unit* direction and the shapes of
nearby terminal groups. The length of the lead, actual wire contacts, text,
handles and native route membership are withheld. Only unresolved leads are scored.
A suggestion cannot establish electrical continuity.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
from statistics import median

from dwg_audit.terminal_label_ranker import decode_network, score

SCHEMA = "terminal-lead-mlp-v1"
SUPERVISION = "native_wire_end"
FEATURES = (
    "forward", "across", "log_forward", "log_across", "direction_cosine",
    "lateral_alignment", "marker_parallel", "group_offset", "group_lateral",
    "group_radius", "entry_depth", "front_obstruction", "nearest_row",
)
MAX_MARKERS = 64
# This is a difference of logits, not a probability of correct wiring.
MIN_MARGIN = 1.0


@dataclass(frozen=True, slots=True)
class Marker:
    port_id: str
    owner: str
    point: tuple
    axis: tuple
    length: float


@dataclass(frozen=True, slots=True)
class Field:
    ids: tuple
    features: tuple


def _offset(point, start, direction, scale):
    x, y = (point[0] - start[0]) / scale, (point[1] - start[1]) / scale
    dx, dy = direction
    return x * dx + y * dy, abs(y * dx - x * dy)


def _unit(vector):
    size = math.hypot(*vector)
    if math.isfinite(size) and size > 1e-8:
        return tuple(x / size for x in vector)


class LeadLayout:
    """Only physical geometry is indexed. No contact or target fields are read."""

    def __init__(self, ports):
        self.names = {}
        self.pages = defaultdict(list)
        self.owners = defaultdict(list)
        for p in ports:
            if p.category not in ("端子", "装置端子") or p.instance_path != "/" + p.insert_handle:
                continue
            if p.validation.get("definition_path") != p.instance_path:
                continue
            vector = p.end_x - p.start_x, p.end_y - p.start_y
            axis = _unit(vector)
            point = ((p.start_x + p.end_x) / 2, (p.start_y + p.end_y) / 2)
            if not axis or not all(map(math.isfinite, point)):
                continue
            marker = Marker(p.record_id, p.insert_handle, point, axis, math.hypot(*vector))
            scope = p.file_id, p.sheet_id
            self.names[scope, marker.port_id] = getattr(p, "endpoint_identity", None)
            self.pages[scope].append(marker)
            self.owners[scope, marker.owner].append(marker)
        self.scales = {k: median(m.length for m in markers) for k, markers in self.pages.items()}

    def field(self, scope, start, vector):
        direction = _unit(vector)
        if direction is None or scope not in self.scales or not all(map(math.isfinite, start)):
            return None
        unit = self.scales[scope]
        nearby = []
        for marker in self.pages[scope]:
            forward, cross = _offset(marker.point, start, direction, unit)
            if .1 < forward <= 72 + 1e-8 and cross <= 12 + 1e-8:
                nearby.append((marker, forward, cross))
                if len(nearby) > MAX_MARKERS:
                    return None
        if not nearby:
            return None
        features = []
        for marker, along, across in nearby:
            siblings = self.owners[scope, marker.owner]
            center = tuple(math.fsum(s.point[i] for s in siblings) / len(siblings) for i in range(2))
            depth, lateral = _offset(center, marker.point, direction, unit)
            first = min(_offset(s.point, start, direction, unit)[0] for s in siblings)
            obstruction = max((1 / (1 + y * y) for m, x, y in nearby if x < along - .05
                               and m.owner != marker.owner), default=0.)
            features.append((
                along / 72, across / 12, math.log1p(along) / 4, math.log1p(across) / 3,
                along / math.hypot(along, across), 1 / (1 + across * across),
                abs(math.sumprod(marker.axis, direction)), math.tanh(depth / 3), math.tanh(lateral / 3),
                math.tanh(math.hypot(depth, lateral) / 3), math.tanh((along - first) / 4),
                obstruction, math.tanh((across - min(y for _, _, y in nearby)) / 2),
            ))
        return Field(tuple(m.port_id for m, _, _ in nearby), tuple(features))


def decode_model(raw, expected_sha):
    return decode_network(raw, expected_sha, SCHEMA, SUPERVISION, FEATURES)


def bundled_model():
    from dwg_audit._lead_weights import MODEL, SHA256

    return decode_model(MODEL, SHA256)


def compare_lead(model, field, expected_id=None):
    if (not field or (expected_id is not None and field.ids.count(expected_id) != 1)
            or len(set(field.ids)) != len(field.ids)):
        return dict(status="outside_field")
    if len(field.ids) == 1:
        return dict(status="single", size=1)
    if not model:
        return dict(status="unavailable")
    scores = [score(model, f) for f in field.features]
    top, runner = sorted(range(len(scores)), key=lambda i: -scores[i])[:2]
    margin = scores[top] - scores[runner]
    status = "uncertain" if margin < MIN_MARGIN else "agrees" if field.ids[top] == expected_id else "different"
    if expected_id is None and status != "uncertain":
        status = "suggested"
    result = dict(status=status, version=model["version"], size=len(scores), margin=round(margin, 5))
    if status != "uncertain":
        result["top_id"] = field.ids[top]
    return result
