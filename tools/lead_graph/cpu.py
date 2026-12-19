"""Standard-library reference for the offline candidate. Never imported by the app."""

import hashlib
import json
import math

from .geometry import PORT, graph


def load(path, digest):
    try:
        raw = path.read_bytes()
        if len(raw) > 500000 or hashlib.sha256(raw).hexdigest() != digest:
            return None
        data = json.loads(raw)
        if (
            data["version"] != "lead-graph-exp-1"
            or data["variant"] != "graph"
            or not 0.5 <= data["cutoff"] <= 1
        ):
            return None
        sizes = {"start.0": (14, 24), "end": (24, 1), "joint.0": (56, 24), "joint.2": (24, 1)}
        for i in range(3):
            sizes[f"messages.{i}"] = (32, 24)
            sizes[f"updates.{i}"] = (48, 24)
        weights = data["state"]
        if len(weights) != 2 * len(sizes):
            return None
        for k, (n, m) in sizes.items():
            w, b = weights[k + ".weight"], weights[k + ".bias"]
            if (
                len(b) != m
                or len(w) != m
                or any(len(row) != n for row in w)
                or any(not math.isfinite(v) or abs(v) > 100 for row in [*w, b] for v in row)
            ):
                return None
        return weights, data["cutoff"]
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return None


def infer(model, nodes, unit):
    if model is None:
        return None
    weights, cutoff = model
    x, links, ef = graph(nodes, unit)

    def layer(k, row):
        return [math.sumprod(w, row) + b for w, b in zip(weights[k + ".weight"], weights[k + ".bias"])]

    def hidden(k, row):
        return [max(0.0, v) for v in layer(k, row)]

    def prob(v):
        return 1 / (1 + math.exp(-max(-80.0, min(v, 80.0))))

    h = [hidden("start.0", v) for v in x]
    for step in range(3):
        received = [[0.0] * 24 for _ in x]
        for (i, j), f in zip(links, ef):
            for a, b in ((i, j), (j, i)):
                message = hidden(f"messages.{step}", h[a] + f)
                received[b] = [p + q for p, q in zip(received[b], message)]
        h = [[a + b for a, b in zip(v, hidden(f"updates.{step}", v + r))] for v, r in zip(h, received)]
    joints = {}
    for (i, j), f in zip(links, ef):
        row = [a + b for a, b in zip(h[i], h[j])] + [abs(a - b) for a, b in zip(h[i], h[j])]
        joints[i, j] = prob(layer("joint.2", hidden("joint.0", row + f))[0])
    ports = {i: prob(layer("end", v)[0]) for i, v in enumerate(h) if nodes[i].kind == PORT}
    prediction = {i for i, p in ports.items() if p >= 0.5}
    confidence = min((max(p, 1 - p) for p in ports.values()), default=0.0)
    return {
        "ports": ports,
        "joints": joints,
        "choice": prediction if confidence > cutoff and prediction else None,
    }
