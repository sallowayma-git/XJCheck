"""Geometry only. No identities, declarations, or training dependencies."""

import math
from dataclasses import dataclass

WIRE, DOT, PORT, FRAME = range(4)
END, TEE, CROSS, GAP, NEAR = range(5)
EPS = 0.001


@dataclass(frozen=True)
class Stroke:
    kind: int
    a: tuple
    b: tuple
    layer: int

    @property
    def mid(self):
        return ((self.a[0] + self.b[0]) / 2, (self.a[1] + self.b[1]) / 2)


def delta(a, b):
    return a[0] - b[0], a[1] - b[1]


def dot(u, v):
    return u[0] * v[0] + u[1] * v[1]


def cross(u, v):
    return u[0] * v[1] - u[1] * v[0]


def direction(s):
    d = delta(s.b, s.a)
    size = math.hypot(*d) or 1
    return d[0] / size, d[1] / size


def point_distance(p, s):
    v = delta(s.b, s.a)
    t = min(1.0, max(0.0, dot(delta(p, s.a), v) / (dot(v, v) or 1)))
    return math.hypot(p[0] - s.a[0] - v[0] * t, p[1] - s.a[1] - v[1] * t)


def relation(s, t, tol):
    """Classify drawn contacts before using any record as supervision."""
    a, b = (s.mid,) * 2 if s.kind == PORT else (s.a, s.b)
    c, d = (t.mid,) * 2 if t.kind == PORT else (t.a, t.b)
    end = min(math.dist(a, c), math.dist(a, d), math.dist(b, c), math.dist(b, d))
    if end <= tol:
        return END, end
    if s.kind == PORT or t.kind == PORT:
        return NEAR, end
    dist = min(point_distance(a, t), point_distance(b, t), point_distance(c, s), point_distance(d, s))
    if dist <= tol:
        return TEE, dist
    u, v = delta(b, a), delta(d, c)
    if (
        cross(u, delta(c, a)) * cross(u, delta(d, a)) < 0
        and cross(v, delta(a, c)) * cross(v, delta(b, c)) < 0
    ):
        return CROSS, 0.0
    if abs(cross(direction(s), direction(t))) < 1e-5 and abs(cross(direction(s), delta(c, a))) <= tol:
        return GAP, end
    return NEAR, dist


def shape_key(strokes):
    # Drawing-unit shape audit, translation, D4 and segment-order independent.
    points = [p for s in strokes for p in (s.a, s.b)]
    variants = []
    for i in (0, 1):
        for dx in (-1, 1):
            for dy in (-1, 1):
                pts = [(dx * p[i], dy * p[1 - i]) for p in points]
                x, y = map(min, zip(*pts))
                pts = [(round(a - x, 1), round(b - y, 1)) for a, b in pts]
                variants.append(tuple(sorted(tuple(sorted(pair)) for pair in zip(pts[::2], pts[1::2]))))
    return min(variants)


def nearby(s, t, r):
    return (
        min(s.a[0], s.b[0]) - r <= max(t.a[0], t.b[0])
        and min(t.a[0], t.b[0]) - r <= max(s.a[0], s.b[0])
        and min(s.a[1], s.b[1]) - r <= max(t.a[1], t.b[1])
        and min(t.a[1], t.b[1]) - r <= max(s.a[1], s.b[1])
    )


def graph(nodes, unit):
    # The query is always the first segment, oriented away from the source.
    seed = nodes[0]
    u = direction(seed)
    x, links, features = [], [], []
    for i, s in enumerate(nodes):
        d = delta(s.mid, seed.a)
        along = dot(u, d) / unit
        side = abs(cross(u, d)) / unit
        f = [float(k == s.kind) for k in range(4)] + [float(k == s.layer) for k in range(3)]
        x.append(
            f
            + [
                float(i == 0),
                math.log1p(math.dist(s.a, s.b) / unit),
                math.asinh(along),
                math.log1p(side),
                abs(dot(u, direction(s))),
                math.log1p(math.dist(s.mid, seed.b) / unit),
                1 / (1 + side),
            ]
        )
        for j in range(i):
            t = nodes[j]
            if not nearby(s, t, 2 * unit):
                continue
            kind, distance = relation(s, t, EPS * unit)
            if distance > 2 * unit:
                continue
            links.append((j, i))
            features.append(
                [float(kind == k) for k in range(5)]
                + [
                    distance / unit,
                    abs(dot(direction(s), direction(t))),
                    math.log1p(math.dist(s.mid, t.mid) / unit),
                ]
            )
    return x, links, features


def traverse(nodes, unit):
    """Fixed normalized tolerance. Interior joints need a visible dot."""
    dots = [s.a for s in nodes if s.kind == DOT]
    todo = [0]
    visited, found = {0}, set()
    while todo:
        i = todo.pop()
        s = nodes[i]
        for j, t in enumerate(nodes):
            if j in visited or t.kind not in (WIRE, PORT):
                continue
            kind, _ = relation(s, t, EPS * unit)
            if kind == END or (
                kind in (CROSS, TEE)
                and any(max(point_distance(p, s), point_distance(p, t)) <= EPS * unit for p in dots)
            ):
                visited.add(j)
                if t.kind == PORT:
                    found.add(j)
                else:
                    todo.append(j)
    return found
