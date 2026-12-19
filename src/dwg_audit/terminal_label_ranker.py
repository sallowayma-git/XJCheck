"""Read-only local ranking of visible text near a registered terminal.

A model score is neither a pin identity nor evidence of continuity. Only the
geometric and character-shape features below reach the network. Reciprocal
CAD references are held out as comparison targets, never fed to the scorer.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import math
import time

from dwg_audit.audit.cross_page_native_targets import _verified_terminal
from dwg_audit.domain.models import is_invisible_text

FEATURES = (
    "device_terminal", "along_wire", "across_wire", "abs_along_wire", "abs_across_wire",
    "distance", "along_text", "above_text", "abs_along_text", "abs_above_text",
    "box_distance", "wire_alignment", "width", "digit_fraction", "letter_fraction",
    "length", "has_space", "all_digits",
    "insert_along_text", "insert_above_text", "insert_abs_along", "insert_abs_above",
    "insert_distance", "insert_box_distance", "other_insert_distance",
    "pins_along_text", "pins_above_text", "pins_abs_along", "pins_abs_above",
    "pins_distance", "pins_box_distance", "other_pins_distance",
    "attachment_insert_distance", "attachment_other_insert", "attachment_insert_margin",
    "attachment_pins_distance", "attachment_other_pins", "attachment_pins_margin",
)
SCHEMA = "terminal-text-mlp-v3"
SUPERVISION = "reciprocal_cad"
RADIUS = 4.5
# Roundoff from transforming the four text corners can move a point on the
# search circle by a few ulps. This is in text heights, not a wire tolerance.
WINDOW_LIMIT = RADIUS + 1e-10
MAX_WINDOW = 40
EXACT = .001


@dataclass(frozen=True, slots=True)
class Label:
    handle: str
    value: str
    center: tuple[float, float]
    axis: tuple[float, float]
    height: float
    width: float
    box_height: float
    attachment: tuple[float, float]


@dataclass(frozen=True, slots=True)
class ContactView:
    marker: str
    features: tuple[tuple[float, ...], ...]


@dataclass(frozen=True, slots=True)
class Window:
    port_id: str
    file_id: str
    sheet_id: str
    labels: tuple[Label, ...]
    features: tuple[tuple[float, ...], ...]
    target: int | None
    wire: tuple[str, int]
    owner: str
    outside_reference: tuple[str, str, float] | None = None
    extra_wires: tuple[tuple[str, int], ...] = ()
    local_pin: bool = False
    shared_display: bool = False
    symbol_display: bool = False
    other_views: tuple[ContactView, ...] = ()

    @property
    def wires(self):
        return (self.wire, *self.extra_wires)


@dataclass(frozen=True, slots=True)
class Anchor:
    point: tuple[float, float]
    directions: tuple[tuple[float, float], ...]
    wires: tuple[tuple[str, int], ...]


def _label(text):
    if (text.source_block_name or text.entity_type not in ("TEXT", "MTEXT") or not text.handle
            or text.dxf_visible is not True or is_invisible_text(text) or not text.normalized_text
            or len(text.normalized_text) > 64 or not text.height or not math.isfinite(text.height)
            or text.height <= 0):
        return
    try:
        layout = json.loads(text.text_geometry_json or "{}")
        corners = layout["corners"]
        if layout.get("in_xy_plane") is not True:
            return
        if len(corners) != 4 or any(len(c) != 2 or not all(map(math.isfinite, c)) for c in corners):
            return
        a, b, _, d = corners
        w, h = math.dist(a, b), math.dist(a, d)
        if min(w, h) <= 0 or not all(map(math.isfinite, (w, h))):
            return
        axis = ((b[0] - a[0]) / w, (b[1] - a[1]) / w)
        center = (sum(c[0] for c in corners) / 4, sum(c[1] for c in corners) / 4)
        # MTEXT has nine alignment points in its oriented layout. A long
        # string may span the next device even when its attachment does not.
        # Plain TEXT lacks this grid. Do not assume it was left aligned.
        attachment = center
        index = layout.get("attachment_point")
        if text.entity_type == "MTEXT" and type(index) is int and 1 <= index <= 9:
            row, column = divmod(index - 1, 3)
            attachment = tuple(x + column / 2 * (y - x) + row / 2 * (z - x)
                               for x, y, z in zip(a, b, d))
        return Label(text.handle, text.normalized_text, center, axis, text.height, w, h, attachment)
    except (TypeError, ValueError, KeyError):
        return


def _relative_to(label, origin, rival_distance):
    """Distances to this symbol and to competing symbols, in text coordinates."""
    dx, dy = ((c - p) / label.height for c, p in zip(label.center, origin))
    tx, ty = label.axis
    u, v = dx * tx + dy * ty, dy * tx - dx * ty
    gap = math.hypot(max(0., abs(u) - label.width / (2 * label.height)),
                     max(0., abs(v) - label.box_height / (2 * label.height)))
    return tuple(max(-RADIUS, min(RADIUS, x)) / 2
                 for x in (u, v, abs(u), abs(v), math.hypot(u, v), gap, rival_distance))


def _features(anchor, device_terminal, label):
    height = label.height
    dx, dy = ((c - p) / height for c, p in zip(label.center, anchor.point))
    dist = math.hypot(dx, dy)
    if dist > WINDOW_LIMIT:
        return
    tx, ty = label.axis
    horizontal, vertical = dx * tx + dy * ty, dy * tx - dx * ty
    width = label.width / height
    gap = math.hypot(max(0., abs(horizontal) - width / 2),
                     max(0., abs(vertical) - label.box_height / height / 2))
    s = label.value
    # Several leads ending at the same physical pin are one observation. Pool
    # their projections symmetrically, without connecting the leads together.
    projections = []
    for ux, uy in anchor.directions:
        u, v = dx * ux + dy * uy, dy * ux - dx * uy
        projections.append((u, v, abs(u), abs(v), abs(tx * ux + ty * uy)))
    along, across, abs_along, abs_across, alignment = (
        math.fsum(values) / len(projections) for values in zip(*projections))
    return (float(device_terminal), along / 2, across / 2, abs_along / 2, abs_across / 2, dist / 2,
            horizontal / 2, vertical / 2, abs(horizontal) / 2, abs(vertical) / 2,
            gap / 2, alignment, min(2., width / 4),
            sum(c.isdigit() for c in s) / len(s), sum(c.isalpha() for c in s) / len(s),
            min(2., len(s) / 6), float(any(c.isspace() for c in s)), float(s.isdigit()))


def _reference(port):
    if (not _verified_terminal(port) or port.validation.get("stale_suspect") is not False
            or not port.label.get("resolved") or not port.label.get("handle")
            or not port.label.get("normalized")):
        return
    ref = port.label
    expected = ref["normalized"]
    if port.category == "装置端子":
        ref = port.pin
        if (not ref.get("resolved") or ref.get("resolution_method") != "instance_term_text"
                or not ref.get("normalized") or ref.get("handle") == port.label["handle"]):
            return
        expected += ref["normalized"]
    if expected == port.endpoint_identity and ref.get("handle"):
        return ref["handle"], ref["normalized"]


def _wire_key(port, contact):
    return port.file_id, port.sheet_id, contact["wire_handle"], contact["wire_side"]


def _marker(port):
    if (port.category not in ("端子", "装置端子") or not port.marker_handle or not port.insert_handle
            or not port.record_id or port.instance_path != "/" + port.insert_handle
            or port.validation.get("definition_path") != port.instance_path):
        return
    a, b = (port.start_x, port.start_y), (port.end_x, port.end_y)
    if not all(map(math.isfinite, (*a, *b))) or math.dist(a, b) <= EXACT:
        return
    return tuple((x + y) / 2 for x, y in zip(a, b))


def _lead(port, contact, wires, claims, mid):
    key = _wire_key(port, contact)
    side = key[3]
    if side not in (0, 1) or claims[key] != 1 or len(wires[key[:3]]) != 1:
        return
    wire, = wires[key[:3]]
    start = (wire.start_x, wire.start_y)
    end = (wire.end_x, wire.end_y)
    point, far = (start, end) if side == 0 else (end, start)
    length = math.dist(point, far)
    if (not all(map(math.isfinite, (*mid, *point, *far, contact["x"], contact["y"], length)))
            or length <= EXACT
            or math.dist((contact["x"], contact["y"]), point) > EXACT or math.dist(point, mid) > EXACT):
        return
    return point, ((far[0] - point[0]) / length, (far[1] - point[1]) / length)


def _anchor(port, wires, claims):
    mid = _marker(port)
    if not mid or not port.wire_contacts:
        return
    points, directions, keys = [], [], []
    for contact in port.wire_contacts:
        lead = _lead(port, contact, wires, claims, mid)
        if not lead:
            return
        point, direction = lead
        # Duplicate rays and competing or separated endpoints are not a branch.
        if (any(handle == contact["wire_handle"] for handle, _ in keys)
                or any(math.dist(point, p) > EXACT for p in points)
                or any(math.dist(direction, v) <= EXACT for v in directions)):
            return
        points.append(point)
        directions.append(direction)
        keys.append((contact["wire_handle"], contact["wire_side"]))
    return Anchor(points[0] if len(points) == 1 else mid, tuple(directions), tuple(sorted(keys)))


def _nearby(grid, point):
    for size, cells in grid.items():
        x, y = (math.floor(v / size) for v in point)
        for i in range(x - 1, x + 2):
            for j in range(y - 1, y + 2):
                yield from cells.get((i, j), ())


def _layout(ports, symbols, buckets, attachments):
    """Model-space geometry only. No label pointers, resolved values or scores."""
    points = defaultdict(set)
    for p in ports:
        if (point := _marker(p)) is not None:
            points[p.file_id, p.sheet_id, p.instance_path].add(point)
    inserts = defaultdict(list)
    for symbol in symbols:
        key = symbol.file_id, symbol.sheet_id, symbol.instance_path
        if key in points and symbol.instance_path == "/" + symbol.insert_handle:
            xy = symbol.insert_x, symbol.insert_y
            if all(map(math.isfinite, xy)):
                inserts[key].append(xy)
    centers, rivals = {}, defaultdict(list)
    for key, pts in points.items():
        center = tuple(math.fsum(values) / len(pts) for values in zip(*pts))
        origin = inserts[key][0] if len(inserts[key]) == 1 else center
        centers[key] = origin, center
        for kind, point in enumerate(centers[key]):
            for is_attachment, grid in enumerate((buckets, attachments)):
                for label in _nearby(grid[key[:2]], point):
                    location = label.attachment if is_attachment else label.center
                    dist = math.dist(point, location) / label.height
                    if dist <= WINDOW_LIMIT:
                        rivals[key[:2], kind, is_attachment, label].append((min(RADIUS, dist), key))
    # Two closest distinct instances suffice to look up the nearest competitor.
    nearest = {k: sorted(distances)[:2] for k, distances in rivals.items()}

    def context(key, label):
        values, placement = (), ()
        for kind, origin in enumerate(centers[key]):
            other, rival = (next((d for d, k in nearest.get((key[:2], kind, a, label), ())
                                  if k != key), RADIUS) for a in (0, 1))
            values += _relative_to(label, origin, other)
            distance = min(RADIUS, math.dist(origin, label.attachment) / label.height)
            placement += (distance / 2, rival / 2, (distance - rival) / 2)
        return values + placement

    return context


def _local_pin_reference(port, native_refs):
    """An explicit zero equipment label may coexist with a proven local pin.

    Only the exact slot's own visible reciprocal TEXT is admissible. A number
    adopted from another slot or printed inside a definition cannot qualify.
    """
    if (port.category != "装置端子" or port.endpoint_identity or port.label.get("handle")
            or set(port.reason_codes or ()) != {"missing_label_reference"}):
        return
    refs = native_refs.get((port.file_id, port.sheet_id, port.insert_handle)) or {}
    if (not refs.get("visible") or refs.get("label_reference") != "zero"
            or port.marker_handle not in refs.get("point_markers", ())
            or refs.get("pin_references", {}).get(port.port_number) != "reciprocal"):
        return
    pin = refs.get("pin_texts", {}).get(port.port_number) or {}
    if (pin.get("handle") and pin.get("normalized") and pin.get("reciprocal_ok") is True
            and pin.get("resolved") is True and port.pin.get("reciprocal_ok") is True
            and pin.get("resolution_method") == "instance_term_text"
            and pin["handle"] == port.pin.get("handle") and pin["normalized"] == port.pin.get("normalized")):
        return pin["handle"], pin["normalized"]


def _direct_or_shared(port, refs):
    """Keep a proven shared symbol display separate from a slot's own text."""
    if not refs:
        return "direct"
    if refs.get("label_reference") != "reciprocal":
        return None
    if port.category == "端子":
        return "direct"
    slot = refs.get("pin_references", {}).get(port.port_number)
    pins = refs.get("pin_texts", {})
    handle = port.pin.get("handle")
    if slot == "reciprocal" and pins.get(port.port_number, {}).get("handle") == handle:
        return "direct"
    if slot == "zero" and {p.get("handle") for p in pins.values()} == {handle}:
        return "shared"
    return None


def _symbol_display_reference(port, refs):
    """An exclusive display belongs to the INSERT, without independent pin text.

    It may be an equipment name or even a full-looking engineering address.
    None of the individual pins acquires that identity.
    """
    if (port.category not in ("端子", "装置端子") or not refs or not port.port_number
            or port.pin.get("resolved") or port.pin.get("handle") or port.pin.get("normalized")
            or port.validation.get("reciprocal_ok") is not True
            or port.validation.get("handle_resolved") is not True
            or port.validation.get("stale_suspect") is not False):
        return
    label = port.label
    if (refs.get("label_reference") != "reciprocal" or label.get("resolved") is not True
            or not label.get("handle") or label["handle"] != refs.get("exclusive_label_handle")
            or refs.get("shared_label") or not label.get("normalized") or refs.get("pin_texts")):
        return
    slots = refs.get("pin_references")
    reasons = set(port.reason_codes or ())
    if slots == {}:
        # An inspected INSERT with no slot fields is distinct from a missing
        # evidence record or a missing entry among other numbered slots.
        if (port.category != "装置端子" or port.endpoint_identity or port.pin
                or reasons != {"unresolved_pin_text"}):
            return
    elif not slots or port.port_number not in slots or set(slots.values()) != {"zero"}:
        return
    elif port.category == "端子":
        if port.endpoint_identity != label["normalized"] or reasons != {"nonreciprocal_pin"}:
            return
    elif port.endpoint_identity or reasons != {"unresolved_pin_text", "nonreciprocal_pin"}:
        return
    return label["handle"], label["normalized"]


def _other_views(port, anchor, visible, siblings, grid, context):
    """Compare an ordinary terminal's one display from distinct contact points.

    A view only contributes when the complete candidate set is identical.
    No other contact can introduce a text, provide the correct answer, lend a
    pin number or create an electrical connection.
    """
    if (port.category != "端子" or port.pin or len(siblings) < 2
            or not 2 <= len(visible) <= MAX_WINDOW
            or len({label.handle for label in visible}) != len(visible)
            or len({marker for marker, _ in siblings}) != len(siblings)):
        return ()
    alternatives = set(visible)
    key = port.file_id, port.sheet_id, port.instance_path
    views = []
    seen = [anchor.point]
    for marker, other in siblings:
        if marker == port.marker_handle:
            continue
        if any(math.dist(point, other.point) <= EXACT for point in seen):
            return ()
        seen.append(other.point)
        nearby = [label for label in _nearby(grid, other.point)
                  if math.dist(label.center, other.point) <= WINDOW_LIMIT * label.height]
        if len(nearby) != len(visible) or set(nearby) != alternatives:
            continue
        # Use the current window's ordering. Neither iteration order nor a
        # candidate's original CAD owner is a scoring input.
        features = [_features(other, False, label) for label in visible]
        if all(features):
            views.append(ContactView(marker, tuple(f + context(key, label) for f, label in zip(features, visible))))
    return tuple(sorted(views, key=lambda view: view.marker))


def label_windows(ports, texts, lines, *, nonplanar=(), symbols=(), native_refs=None, counts=None,
                  unranked_displays=None, reference_gaps=None):
    """One project per call. Build the full window before looking up the reference.

    Index by the power-of-two height band so the same normalized radius works
    on different drawing scales. A missing reference in the window is a miss,
    never an excuse to insert the known answer or label a neighbour positive.
    """
    if counts is None:
        counts = Counter()
    ports = tuple(ports)
    wires, claims = defaultdict(list), Counter()
    for line in lines:
        if (not line.source_block_name and line.source_entity_type == "LINE"
                and line.dxf_visible is True and (line.file_id, line.handle) not in nonplanar):
            wires[line.file_id, line.sheet_id, line.handle].append(line)
    buckets = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    attachments = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    visible_by_handle = {}
    for text in texts:
        label = _label(text)
        if label:
            scope = text.file_id, text.sheet_id
            key = *scope, label.handle
            visible_by_handle[key] = label if key not in visible_by_handle else None
            size = WINDOW_LIMIT * 2 ** math.ceil(math.log2(label.height))
            # Query alignment points in their own cells. A text centre can
            # lie more than a cell away from the associated insertion point.
            for grid, xy in ((buckets, label.center), (attachments, label.attachment)):
                cell = tuple(math.floor(x / size) for x in xy)
                grid[scope][size][cell].append(label)
    records = Counter()
    physical = []
    pin_owners = defaultdict(set)
    label_owners = defaultdict(set)
    for port in ports:
        records[port.file_id, port.sheet_id, port.record_id] += 1
        if port.category in ("端子", "装置端子"):
            counts["terminal_ports"] += 1
        if (port.label or {}).get("handle"):
            label_owners[port.file_id, port.sheet_id, port.label["handle"]].add(port.instance_path)
        for contact in port.wire_contacts:
            claims[_wire_key(port, contact)] += 1
        key = port.file_id, port.sheet_id, port.insert_handle
        refs = (native_refs or {}).get(key)
        if native_refs is not None and (not refs or not refs.get("visible")
                                        or port.marker_handle not in refs.get("point_markers", ())):
            continue
        if _marker(port) is not None:
            physical.append(port)
            if port.pin.get("handle"):
                pin_owners[port.file_id, port.sheet_id, port.pin["handle"]].add(port.instance_path)
    context = _layout(physical, symbols, buckets, attachments)
    anchors, ordinary = {}, defaultdict(list)
    for port in physical:
        key = port.file_id, port.sheet_id, port.record_id
        if records[key] != 1:
            continue
        anchor = anchors[key] = _anchor(port, wires, claims)
        raw = (native_refs or {}).get((port.file_id, port.sheet_id, port.insert_handle)) or {}
        if (anchor and port.category == "端子" and not port.pin and not raw.get("pin_references")):
            ordinary[port.file_id, port.sheet_id, port.instance_path].append((port.marker_handle, anchor))
    for port in physical:
        scope = port.file_id, port.sheet_id
        if (*scope, port.record_id) not in anchors:
            continue
        refs = (native_refs or {}).get((*scope, port.insert_handle))
        anchor = anchors[*scope, port.record_id]
        if not anchor:
            # The display belongs to the INSERT even if the reported lead
            # fails the physical checks. Keep it outside all model windows,
            # pin identities, opposite-end lookups and training examples.
            if unranked_displays is not None and port.wire_contacts:
                display = _symbol_display_reference(port, refs)
                if display and len(label_owners[*scope, display[0]]) == 1:
                    label = visible_by_handle.get((*scope, display[0]))
                    if (label and label.value == display[1]
                            and math.dist(label.center, _marker(port)) <= WINDOW_LIMIT * label.height):
                        unranked_displays[*scope, port.record_id] = (port.instance_path, label)
            continue
        counts["physical_anchors"] += 1
        ref = _reference(port)
        if ref:
            mode = _direct_or_shared(port, refs)
        elif refs and (ref := _local_pin_reference(port, native_refs)):
            mode = "local"
        else:
            mode = "symbol"
            ref = _symbol_display_reference(port, refs)
        if mode is None:
            ref = None
        elif ref and (mode == "symbol" or port.category == "装置端子"):
            owners = label_owners if mode == "symbol" else pin_owners
            if len(owners[*scope, ref[0]]) != 1:
                ref = None
        if not ref:
            counts["no_reference"] += 1
            if reference_gaps is not None:
                # A physical lead survives even when no label can supervise
                # a comparison. Do not promote the nearest text to a target.
                handle = (port.label or {}).get("handle")
                if not handle:
                    reason = "missing_label"
                elif (refs or {}).get("shared_label") or len(label_owners[*scope, handle]) > 1:
                    reason = "shared_label"
                else:
                    reason = "unverified_reference"
                reference_gaps[*scope, port.record_id] = reason
            continue
        point = anchor.point
        visible, vectors = [], []
        for label in _nearby(buckets[scope], point):
            features = _features(anchor, port.category == "装置端子", label)
            if features is not None:
                visible.append(label)
                vectors.append(features + context((*scope, port.instance_path), label))
        other_views = _other_views(port, anchor, visible, ordinary.get((*scope, port.instance_path), ()),
                                   buckets[scope], context)
        registered = visible_by_handle.get((*scope, ref[0]))
        target, outside = None, None
        if registered and registered.value == ref[1]:
            target = next((i for i, label in enumerate(visible) if label is registered), None)
            if target is None:
                outside = (*ref, round(math.dist(point, registered.center), 3))
        yield Window(port.record_id, *scope, tuple(visible), tuple(vectors), target,
                     anchor.wires[0], port.instance_path, outside, anchor.wires[1:],
                     local_pin=mode == "local", shared_display=mode == "shared", symbol_display=mode == "symbol",
                     other_views=other_views)


def decode_model(raw, expected_sha):
    return decode_network(raw, expected_sha, SCHEMA, SUPERVISION, FEATURES)


def decode_network(raw, expected_sha, schema, supervision, features):
    if not raw or len(raw) > 65536 or sha256(raw.encode()).hexdigest() != expected_sha:
        raise ValueError("Invalid model checksum")
    model = json.loads(raw)
    if (model["schema"] != schema or model["supervision"] != supervision
            or model["features"] != list(features) or not isinstance(model["version"], str)
            or not model["version"] or len(model["version"]) > 48):
        raise ValueError("Unexpected terminal model")
    hidden, bias, out = model["hidden"], model["bias"], model["out"]
    if (not 1 <= len(hidden) <= 32 or len(hidden) != len(bias) or len(out) != len(bias)
            or any(len(row) != len(features) for row in hidden)
            or any(type(x) not in (int, float) or not math.isfinite(x) or abs(x) > 100
                   for row in (*hidden, bias, out) for x in row)):
        raise ValueError("Invalid network dimensions or weights")
    return model


def bundled_model():
    from dwg_audit._terminal_weights import MODEL, SHA256

    return decode_model(MODEL, SHA256)


def score(model, features):
    return sum(w * math.tanh(b + math.sumprod(row, features))
               for row, b, w in zip(model["hidden"], model["bias"], model["out"]))


def comparable(group):
    return (group.target is not None and 0 <= group.target < len(group.labels)
            and 2 <= len(group.features) == len(group.labels) <= MAX_WINDOW
            and len({label.handle for label in group.labels}) == len(group.labels))


def view_scores(model, group):
    """Keep the independently trained score and the equal-weight mean separate."""
    individual = [score(model, v) for v in group.features]
    if not group.other_views:
        return individual, individual
    combined = [math.fsum([s, *(score(model, view.features[i]) for view in group.other_views)])
                / (1 + len(group.other_views)) for i, s in enumerate(individual)]
    return individual, combined


def rank_window(model, group, *, include_ties=False):
    """Return an advisory comparison, never an accepted correction."""
    if not comparable(group):
        return
    individual, scores = view_scores(model, group)
    order = sorted(range(len(scores)), key=lambda i: -scores[i])
    target = group.labels[group.target]
    if scores[order[0]] - scores[order[1]] <= 1e-6:
        if not include_ties:
            return
        # Display all equal leaders in a stable order, without selecting one
        # by entity order, native handle or reference agreement.
        tied = sorted((group.labels[i] for i in order if scores[order[0]] - scores[i] <= 1e-6),
                      key=lambda label: (label.value, label.handle))
        return dict(status="tied", model=model["version"], size=len(scores),
                    native=target.value, native_handle=target.handle,
                    candidates=[dict(value=label.value, handle=label.handle) for label in tied],
                    audit_eligible=False, training_eligible=False)
    top = group.labels[order[0]]
    result = dict(status="ranked", model=model["version"], size=len(scores), native=target.value, native_handle=target.handle,
                  top=top.value, top_handle=top.handle, native_rank=sum(s >= scores[group.target] - 1e-6 for s in scores),
                  margin=round(scores[order[0]] - scores[order[1]], 5),
                  agrees=order[0] == group.target, audit_eligible=False, training_eligible=False)
    if group.other_views:
        result["view_count"] = 1 + len(group.other_views)
        result["other_markers"] = [v.marker for v in group.other_views]
        first, second = sorted(range(len(individual)), key=lambda i: -individual[i])[:2]
        if individual[first] - individual[second] <= 1e-6:
            result.update(individual_tied=True, view_changed=True)
        elif first != order[0]:
            previous = group.labels[first]
            result.update(individual_top=previous.value, individual_top_handle=previous.handle, view_changed=True)
    return result


def _compare(artifacts, coverage, model):
    sw = artifacts.superworks
    results, ends, differences = {}, {}, []
    unranked_displays, reference_gaps = {}, {}
    missing_symbols, displays = set(), set()
    counts = Counter()
    native_refs = getattr(sw, "native_symbol_refs", None)
    traced = {(p["file_id"], p["sheet_id"], trace["peer"]["port_id"])
              for p in coverage.ports if (trace := p.get("lead_trace")) and trace.get("status") == "verified"}

    def display_fields(file_id, sheet_id, owner):
        refs = native_refs[file_id, sheet_id, owner.removeprefix("/")]
        return dict(symbol_display=True, pin_slots="zero" if refs["pin_references"] else "absent")

    for window in label_windows(getattr(sw, "ports", ()), artifacts.texts, artifacts.lines,
                                nonplanar=getattr(sw, "nonplanar_lines", ()), symbols=getattr(sw, "symbols", ()),
                                native_refs=native_refs, counts=counts, unranked_displays=unranked_displays,
                                reference_gaps=reference_gaps):
        counts["anchors"] += 1
        key = window.file_id, window.sheet_id, window.port_id
        if window.target is not None:
            if window.symbol_display:
                displays.add((window.file_id, window.sheet_id, window.owner))
            for wire in window.wires:
                ends[window.file_id, window.sheet_id, *wire] = (
                    window.owner, window.labels[window.target].handle)
        if window.target is None:
            counts["missing_target"] += 1
            missing_symbols.add((window.file_id, window.sheet_id, window.owner))
            missing = dict(
                model=model["version"], status="missing_target", size=len(window.labels),
                audit_eligible=False, training_eligible=False)
            if window.outside_reference:
                handle, value, distance = window.outside_reference
                missing.update(native_handle=handle, native=value, distance=distance)
            results[key] = missing
        elif len(window.labels) == 1:
            counts["single"] += 1
            if window.local_pin or window.symbol_display or key in traced:
                label, = window.labels
                results[key] = dict(status="single_reference", native=label.value, native_handle=label.handle,
                                    model=model["version"], size=1, audit_eligible=False, training_eligible=False)
        elif len(window.labels) > MAX_WINDOW:
            counts["crowded"] += 1
        elif not comparable(window):
            counts["ambiguous"] += 1
        else:
            result = rank_window(model, window, include_ties=True)
            results[key] = result
            if result["status"] == "tied":
                counts["tied"] += 1
            else:
                counts["ranked"] += 1
                counts["multi_lead"] += int(bool(window.extra_wires))
                counts["multi_view"] += int(bool(window.other_views))
                counts["view_changed"] += int(bool(result.get("view_changed")))
                counts["dense"] += int(len(window.labels) >= 3)
                counts["agreed" if result["agrees"] else "different"] += 1
                if not result["agrees"]:
                    differences.append((window, result))
        if key in results:
            if window.extra_wires:
                results[key]["lead_count"] = len(window.wires)
            if window.local_pin:
                results[key]["local_pin"] = True
            if window.shared_display:
                results[key]["shared_display"] = True
            if window.symbol_display:
                results[key].update(display_fields(window.file_id, window.sheet_id, window.owner))
    anchored_displays = len(displays)
    for key, (owner, label) in unranked_displays.items():
        displays.add((*key[:2], owner))
        results[key] = dict(status="symbol_reference", native=label.value, native_handle=label.handle,
                            audit_eligible=False, training_eligible=False, **display_fields(*key[:2], owner))
    # A competing reference explains a disagreement. Keep the original
    # score and flag the other owner, without rewriting any ranking or label.
    for window, result in differences:
        others = {other[0] for handle, side in window.wires
                  if (other := ends.get((window.file_id, window.sheet_id, handle, 1 - side)))
                  and other[0] != window.owner and other[1] == result["top_handle"]}
        if len(others) == 1:
            result["opposite_owner"], = others
    changes = []
    for item in coverage.ports:
        peer = (item.get("lead_trace") or {}).get("peer") or (item.get("pin_binding") or {}).get("peer") or {}
        own = item.get("producer_ids") or ()
        is_peer = bool(peer.get("port_id") and peer.get("identity"))
        ids = (peer["port_id"],) if is_peer else own
        scope = item["file_id"], item["sheet_id"]
        matches = [results[*scope, key] for key in ids if (*scope, key) in results
                   and not (is_peer and (*scope, key) in unranked_displays)]
        if len(matches) == 1:
            changes.append((item, dict(matches[0], subject="peer" if is_peer else "terminal")))
        elif not matches and len(ids) == 1 and (reason := reference_gaps.get((*scope, ids[0]))):
            changes.append((item, dict(status="no_reference", reason=reason,
                                       subject="peer" if is_peer else "terminal",
                                       audit_eligible=False, training_eligible=False)))
    for item, result in changes:
        item["label_ranking"] = result
        counts["review_items"] += int(result["status"] == "missing_target" or result.get("agrees") is False)
        counts["no_reference_items"] += int(result["status"] == "no_reference")
        counts["tied_items"] += int(result["status"] == "tied")
        counts["local_items"] += int(bool(result.get("local_pin")) and result["status"] != "missing_target")
        counts["symbol_items"] += int(bool(result.get("symbol_display")) and result["status"] != "missing_target")
        counts["unranked_symbol_items"] += int(result["status"] == "symbol_reference")
        counts["view_changed_items"] += int(bool(result.get("view_changed")))
        counts["multi_lead_items"] += int(bool(result.get("lead_count")) and result["status"] == "ranked")
    return dict(status="complete" if counts["ranked"] else "no_candidates",
                version=model["version"], supervision=model["supervision"], features=len(FEATURES),
                hidden=len(model["bias"]), missing_symbols=len(missing_symbols), display_instances=len(displays),
                anchored_displays=anchored_displays,
                **{k: counts[k] for k in (
                    "terminal_ports", "physical_anchors", "no_reference", "anchors", "ranked", "agreed", "different",
                    "missing_target", "single", "crowded", "ambiguous", "tied", "multi_lead", "dense",
                    "review_items", "local_items", "symbol_items", "unranked_symbol_items", "multi_lead_items",
                    "multi_view", "view_changed", "view_changed_items", "no_reference_items", "tied_items")})


def compare_terminal_labels(artifacts, coverage):
    start = time.perf_counter()
    try:
        summary = _compare(artifacts, coverage, bundled_model())
    except Exception:
        # Coverage and electrical decisions must survive missing, malformed or
        # incompatible optional weights and unsupported reader records.
        logging.getLogger(__name__).warning("Local terminal ranking skipped", exc_info=True)
        summary = dict(status="unavailable", ranked=0, agreed=0, different=0)
    return dict(summary, audit_eligible=False, elapsed_ms=round(1000 * (time.perf_counter() - start), 1))


def verify_peer_labels(artifacts, cases):
    """Check the actual reciprocal CAD text at the marker, without scoring alternatives."""
    sw = artifacts.superworks
    targets = defaultdict(list)
    for item in cases:
        peer = (item.get("lead_trace") or {}).get("peer") or (item.get("pin_binding") or {}).get("peer")
        if peer and peer.get("port_id"):
            targets[item["file_id"], item["sheet_id"], peer["port_id"]].append(item)
    if not targets:
        return
    ports = defaultdict(list)
    owners = defaultdict(set)
    for port in sw.ports:
        scope = port.file_id, port.sheet_id
        if port.pin.get("handle"):
            owners[*scope, port.pin["handle"]].add(port.instance_path)
        key = *scope, port.record_id
        if key in targets:
            ports[key].append(port)
    labels = defaultdict(list)
    for text in artifacts.texts:
        if text.handle:
            labels[text.file_id, text.sheet_id, text.handle].append(text)
    for key, items in targets.items():
        result = dict(subject="peer", status="no_reference", reason="unverified_reference",
                      audit_eligible=False, training_eligible=False)
        if len(ports[key]) == 1:
            port, = ports[key]
            refs = sw.native_symbol_refs.get((*key[:2], port.insert_handle))
            ref = _reference(port)
            point = _marker(port)
            if (point and ref and refs and refs.get("visible") and port.marker_handle in refs["point_markers"]
                    and _direct_or_shared(port, refs) and (port.category != "装置端子"
                    or len(owners[*key[:2], ref[0]]) == 1)):
                handle, value = ref
                matches = labels.get((*key[:2], handle), ())
                result.update(status="missing_target", native=value, native_handle=handle)
                if len(matches) == 1 and (label := _label(matches[0])) and label.value == value:
                    distance = math.dist(point, label.center)
                    result.update(distance=distance, height=label.height)
                    if distance <= WINDOW_LIMIT * label.height:
                        result["status"] = "verified_reference"
        for item in items:
            item["label_ranking"] = result
