"""Frozen geometry scorer. Pure Python, no torch, CAD or record access."""
from hashlib import sha256
from math import exp, isfinite
import json

FEATURES = 18
WIDTH = 24
SEEDS = (11, 23, 37, 53, 71)
SHAPES = {"encode": (WIDTH, FEATURES), "combine": (WIDTH, WIDTH * 3),
          "score": (1, WIDTH), "refuse": (1, WIDTH * 2)}
PARAMETERS = len(SEEDS) * sum(n * (m + 1) for n, m in SHAPES.values())


def load(path, expected):
    try:
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != expected:
            return None
        data = json.loads(raw)
        if data["seeds"] != list(SEEDS) or len(data["models"]) != len(SEEDS):
            return None
        if not 0.5 <= data["threshold"] <= 1 or PARAMETERS > 20_000:
            return None
        for model in data["models"]:
            for key, (n, m) in SHAPES.items():
                w, b = model[key + ".weight"], model[key + ".bias"]
                if len(w) != n or len(b) != n or any(len(v) != m for v in w):
                    return None
                if not all(isfinite(x) for row in [*w, b] for x in row):
                    return None
        return data
    except (OSError, ValueError, UnicodeError, TypeError, KeyError, OverflowError):
        return None


def _linear(model, key, row, relu=False):
    w, b = model[key + ".weight"], model[key + ".bias"]
    values = [sum(map(float.__mul__, map(float, weights), row), bias) for weights, bias in zip(w, b)]
    return [max(0., x) for x in values] if relu else values


def predict(model, features):
    states = [_linear(model, "encode", list(map(float, row)), True) for row in features]
    pool = [max(column) for column in zip(*states)] + [sum(column) / len(states) for column in zip(*states)]
    logits = [_linear(model, "score", _linear(model, "combine", h + pool, True))[0] for h in states]
    logits.append(_linear(model, "refuse", pool)[0])
    best = max(range(len(logits)), key=logits.__getitem__)
    confidence = 1 / sum(exp(x - logits[best]) for x in logits)
    return (None if best == len(states) else best), confidence


def decide(weights, field):
    if weights is None:
        return {"status": "unavailable", "answer": None}
    if not field["features"]:
        return {"status": "empty", "answer": None}
    votes = [predict(model, field["features"]) for model in weights["models"]]
    chosen = consensus(field, votes, weights["threshold"])
    return {"status": "selected" if chosen is not None else "abstain", "answer": chosen, "votes": votes}


def consensus(field, votes, threshold):
    if len(votes) != len(SEEDS):
        return None
    first = votes[0][0]
    if first is None or any(i != first or not p >= threshold for i, p in votes):
        return None
    # An off-path distractor can train refusal, but is never a path witness.
    if field["features"][first][0] == 0:
        return None
    return field["ids"][first]
