"""Read-only, bounded geometry witnesses. Nothing here emits a Pair or a LINE."""
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count
from math import dist

import shapely as sh

from dwg_audit.audit.native_pin_binding import EXACT


@dataclass(frozen=True, slots=True)
class Path:
    # Gaps are in marker lengths. Steps retain the exact projected points on
    # the original drawing, including both sides of a gap.
    cost: float = 0.
    gap: float = 0.
    largest: float = 0.
    tees: int = 0
    crosses: int = 0
    layers: int = 0
    steps: tuple = ()
    terminal_gap: float = 0.
    middle: bool = False
    end_distance: float = 0.

    def extend(self, line, p, q, gap, tee=False, cross=False, other=False, middle=False, end=0.):
        cost = gap + .6 * tee + 1.5 * cross + .25 * other + .5 * middle + .02 * (line is not None)
        return Path(self.cost + cost, self.gap + gap, max(self.largest, gap),
                    self.tees + tee, self.crosses + cross, self.layers + other,
                    self.steps + ((line, p, q, gap, tee, cross, other, middle),),
                    gap if line is None else 0., middle, end)

    def group(self):
        return self.gap > 0, self.tees > 0, self.crosses > 0, self.layers > 0, self.middle


@dataclass(slots=True)
class Result:
    status: str
    hits: dict


def nearby(left, right, radius):
    if not len(left) or not len(right):
        return
    a, b = sh.STRtree(right).query(left, predicate="dwithin", distance=radius)
    connectors = sh.shortest_line(left[a], right[b])
    coords = sh.get_coordinates(connectors).reshape(-1, 2, 2).tolist()
    for i, j, (p, q) in zip(a.tolist(), b.tolist(), coords, strict=True):
        yield i, j, tuple(p), tuple(q)


class Drawing:
    """Dijkstra on visible model-space segments, cut at pins and symbol strokes.

    A stop is opaque in both directions. Pins are physical stops independent of
    whether a candidate is included in the terminal list for a given experiment.
    """
    def __init__(self, wires, terminals, pins, strokes, dots, unit, radius=1.0, spans=None):
        self.wires = wires
        self.terminals = terminals
        self.unit = unit
        self.stops = defaultdict(list)
        self.edges = defaultdict(list)
        self.ends = defaultdict(list)
        self.dotted = defaultdict(set)
        keys = list(wires)
        markers = list(terminals)
        if not keys:
            return
        lines = sh.linestrings([wires[h][:2] for h in keys])
        boundaries = sh.linestrings(strokes) if strokes else []
        body = sh.STRtree(boundaries)
        pins = list(set(pins) | set(terminals.values()))
        points = sh.points(pins) if pins else []
        pin_index = sh.STRtree(points)

        def obstructed(p, q):
            if dist(p, q) <= EXACT:
                return False
            gap = sh.LineString((p, q))
            if len(body.query(gap, predicate="crosses")) or len(body.query(gap, predicate="overlaps")):
                return True
            return any(dist(p, pins[j]) > EXACT and dist(q, pins[j]) > EXACT
                       for j in pin_index.query(gap, predicate="dwithin", distance=EXACT))

        for stops in (points, boundaries):
            for i, _, p, _ in nearby(lines, stops, EXACT):
                self.stops[keys[i]].append(dist(p, wires[keys[i]][0]))
        for cuts in self.stops.values():
            cuts.sort()
        for i, _, p, _ in nearby(lines, sh.points(dots) if dots else [], EXACT):
            self.dotted[keys[i]].add(p)
        targets = sh.points([terminals[k] for k in markers]) if markers else []
        for i, j, p, q in nearby(lines, targets, radius * unit):
            if obstructed(p, q):
                continue
            h = keys[i]
            endpoint = min(wires[h][:2], key=lambda x: dist(q, x))
            end = dist(q, endpoint)
            # A marker projecting just inside the line still has a measured
            # offset from the endpoint. Preserve that offset, never snap it.
            span = (spans or {}).get(markers[j], unit)
            contact = endpoint if EXACT < end <= .015 * span and not obstructed(endpoint, q) else p
            d = dist(contact, q)
            self.ends[h].append((markers[j], p, q, d / unit if d > EXACT else 0.,
                                 dist(contact, endpoint) > EXACT, end / unit, contact))
        for i, j, p, q in nearby(lines, lines, radius * unit):
            if i >= j or obstructed(p, q):
                continue
            a, b = keys[i], keys[j]
            d = dist(p, q)
            endpoints = sum(min(dist(point, x) for x in wires[h][:2]) <= EXACT for point, h in ((p, a), (q, b)))
            dotted = d <= EXACT and any(dist(p, dot) <= EXACT and dist(q, dot) <= EXACT
                                        for dot in self.dotted[a])
            gap = d / unit if d > EXACT else 0.
            flags = gap, endpoints == 1 and not dotted, endpoints == 0 and not dotted
            self.edges[a].append((b, p, q, *flags))
            self.edges[b].append((a, q, p, *flags))

    def interval(self, h, entry, seed=False):
        cuts = self.stops.get(h, ())
        at = dist(self.wires[h][0], entry)
        i = bisect_left(cuts, at - EXACT)
        j = bisect_left(cuts, at + EXACT)
        if not seed and i != j:
            return None
        return (cuts[i-1] if i else -1., cuts[j] if j < len(cuts) else float("inf"))

    def walk(self, seed, side, limit=512):
        if seed not in self.wires or side not in (0, 1):
            return Result("missing", {})
        start = self.wires[seed][side]
        first = Path().extend(seed, start, start, 0., other=self.wires[seed][2])
        serial = count()
        queue = [(first.cost, next(serial), seed, start, first)]
        best = {}
        hits = {}
        while queue:
            cost, _, h, entry, path = heappop(queue)
            initial = h == seed
            zone = self.interval(h, entry, initial)
            if zone is None or (h, zone) in best:
                continue
            if len(best) >= limit:
                return Result("limit", {})
            best[h, zone] = cost
            lo, hi = zone
            origin = self.wires[h][0]
            for k, p, q, gap, middle, end, contact in self.ends[h]:
                if not lo - EXACT <= dist(origin, p) <= hi + EXACT:
                    continue
                if dist(q, start) <= EXACT or dist(p, start) <= EXACT:
                    continue
                hit = path.extend(None, contact, q, gap, middle=middle, end=end)
                if k not in hits or hit.cost < hits[k].cost:
                    hits[k] = hit
            for other, p, q, gap, tee, cross in self.edges[h]:
                if other == seed or min(dist(p, start), dist(q, start)) <= EXACT:
                    continue
                if not lo + EXACT < dist(origin, p) < hi - EXACT:
                    continue
                via = path.extend(other, p, q, gap, tee, cross, self.wires[other][2])
                heappush(queue, (via.cost, next(serial), other, q, via))
        return Result("complete", hits)
