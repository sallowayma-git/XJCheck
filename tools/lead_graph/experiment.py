"""Offline comparison using PyTorch (CPU), NumPy, SciPy and the local audit package.

Run these modules from the repository root with separate, new output directories.
The first argument to dataset is a directory of complete production runs with
their source manifests and findings. Never mix replay variants into that directory.

    python -m tools.lead_graph.dataset RUNS CORPUS
    python -m tools.lead_graph.experiment train CORPUS FROZEN
    python -m tools.lead_graph.experiment test CORPUS FROZEN

The unit of evaluation is a multi-segment LOGGEN record. An answer must match
the full set of registered destinations. Unresolvable queries count as abstentions
for every method. Native ownership and addresses supply labels only.
"""

import json
import math
import random
import time
from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from dwg_audit.terminal_lead_ranker import Field, bundled_model, compare_lead

from .geometry import (
    DOT,
    EPS,
    PORT,
    WIRE,
    Stroke,
    direction,
    graph,
    traverse,
)

SEEDS = (17, 43, 71, 101, 137)
VARIANTS = ("linear", "no_graph", "no_aug", "graph")
VERSION = "lead-graph-exp-1"


def rows(root, split):
    with (root / (split + ".jsonl")).open(encoding="utf8") as f:
        for line in f:
            yield json.loads(line)


def nodes(row):
    return [Stroke(k, tuple(a), tuple(b), l) for k, a, b, l in row["nodes"]]


def augment(strokes, unit, mode, rng):
    # Keep the source fixed. Added wires have no record and no edge supervision.
    out = list(strokes)
    if mode == "dot":
        return [s for s in out if s.kind != DOT], None
    i = rng.choice([j for j, s in enumerate(out) if s.kind == WIRE])
    s = out[i]
    dx, dy = direction(s)

    def moved(p, d):
        return p[0] + d * dx * unit, p[1] + d * dy * unit

    if mode == "jitter":
        out[i] = Stroke(WIRE, s.a, moved(s.b, rng.uniform(-0.0008, 0.0008)), s.layer)
    elif mode == "cut":
        if math.dist(s.a, s.b) <= 0.1 * unit:
            return out, None
        out[i] = Stroke(WIRE, s.a, moved(s.mid, -0.01), s.layer)
        out.append(Stroke(WIRE, moved(s.mid, 0.01), s.b, s.layer))
        return out, (i, len(out) - 1)
    elif mode == "parallel":

        def shift(p):
            return p[0] - dy * unit, p[1] + dx * unit

        out.append(Stroke(WIRE, shift(s.a), shift(s.b), 0))
    elif mode == "cross":
        x, y = s.mid
        out.append(
            Stroke(WIRE, (x - 2 * dy * unit, y + 2 * dx * unit), (x + 2 * dy * unit, y - 2 * dx * unit), 0)
        )
    return out, None


def encode(row, mode=None, rng=None):
    raw = nodes(row)
    unit = row["unit"]
    strokes, cut = augment(raw, unit, mode, rng) if mode else (raw, None)
    x, links, ef = graph(strokes, unit)
    target = set(row["target"])
    y = [int(i in target) if s.kind == PORT and not cut else -1 for i, s in enumerate(strokes)]
    owner = row["owners"]
    ey = []
    for (i, j), f in zip(links, ef):
        label = -1
        if (i, j) == cut:
            label = 0
        elif j < len(owner) and owner[i] is not None and owner[j] is not None:
            same = owner[i] == owner[j]
            if f[0] or f[1]:
                label = int(same)
            elif (f[2] and not same) or (f[3] and f[5] > EPS):
                label = 0
        ey.append(label)
    return x, links, ef, y, ey


def signature(sample):
    x, links, ef, y, ey = sample
    keys = [tuple(round(v, 5) for v in row) for row in x]
    edge = [
        (tuple(sorted((keys[i], keys[j]))), tuple(round(v, 5) for v in f)) for (i, j), f in zip(links, ef)
    ]
    key = (tuple(sorted(keys)), tuple(sorted(edge)))
    labels = (
        tuple(sorted(keys[i] for i, v in enumerate(y) if v == 1)),
        tuple(sorted((edge[i], v) for i, v in enumerate(ey) if v >= 0)),
    )
    return key, labels


def deduplicate(data):
    # Reject indistinguishable inputs with contradictory outcomes before sampling shapes.
    pool = {}
    bad = set()
    for r in data:
        if "excluded" in r:
            continue
        key, labels = signature(encode(r))
        if pool.setdefault(key, (labels, r))[0] != labels:
            bad.add(key)
    groups = defaultdict(list)
    for key, (_, r) in pool.items():
        if key not in bad:
            groups[r["shape"]].append(r)
    print("unique", len(pool), "contradictions", len(bad), "shapes", len(groups), flush=True)
    return groups


class Batch:
    def __init__(self, samples):
        x, e, y, t, links = [], [], [], [], []
        self.slices = []
        for features, pairs, edge, labels, ey in samples:
            start = len(x)
            x.extend(features)
            links.extend((i + start, j + start) for i, j in pairs)
            e.extend(edge)
            y.extend(labels)
            t.extend(ey)
            self.slices.append(slice(start, len(x)))
        self.x = torch.tensor(x, dtype=torch.float32)
        self.links = torch.tensor(links, dtype=torch.long).reshape(-1, 2).T.contiguous()
        self.edge = torch.tensor(e, dtype=torch.float32).reshape(-1, 8)
        self.y = torch.tensor(y, dtype=torch.float32)
        self.t = torch.tensor(t, dtype=torch.float32)


class Model(nn.Module):
    def __init__(self, variant, width=24):
        super().__init__()
        depth = 3 if variant in ("graph", "no_aug") else 0
        if variant == "linear":
            self.start = nn.Identity()
            width = 14
        else:
            self.start = nn.Sequential(nn.Linear(14, width), nn.ReLU())
        self.messages = nn.ModuleList(nn.Linear(width + 8, width) for _ in range(depth))
        self.updates = nn.ModuleList(nn.Linear(2 * width, width) for _ in range(depth))
        self.end = nn.Linear(width, 1)
        self.joint = nn.Linear(width * 2 + 8, 1)
        if variant != "linear":
            self.joint = nn.Sequential(nn.Linear(width * 2 + 8, width), nn.ReLU(), nn.Linear(width, 1))

    def forward(self, batch):
        h = self.start(batch.x)
        a, b = batch.links
        src, dst = torch.cat((a, b)), torch.cat((b, a))
        edges = batch.edge.repeat(2, 1)
        for msg, upd in zip(self.messages, self.updates):
            send = F.relu(msg(torch.cat([h[src], edges], 1)))
            received = torch.zeros_like(h).index_add_(0, dst, send)
            h = F.relu(upd(torch.cat([h, received], 1))) + h
        joint = torch.cat([h[a] + h[b], torch.abs(h[a] - h[b]), batch.edge], 1)
        return self.end(h).flatten(), self.joint(joint).flatten()


def loss(logits, target):
    # Unknown objects do not become negative examples.
    mask = target >= 0
    if not mask.any():
        return logits[mask].sum()
    weights = (mask.sum() - target[mask].sum()) / target[mask].sum().clamp(min=1)
    return F.binary_cross_entropy_with_logits(logits[mask], target[mask], pos_weight=weights.clamp(1, 20))


@torch.no_grad()
def predict(model, batch):
    scores, edges = model(batch)
    scores = torch.sigmoid(scores).numpy()
    pred = []
    for sl in batch.slices:
        prob = scores[sl]
        indices = np.flatnonzero(batch.y[sl].numpy() >= 0)
        selected = set(indices[prob[indices] >= 0.5].tolist())
        confidence = float(np.min(np.maximum(prob[indices], 1 - prob[indices])))
        pred.append((selected, confidence))
    keep = batch.t >= 0
    return pred, (edges[keep] >= 0).long().numpy(), batch.t[keep].long().numpy()


def threshold(pred, valid):
    # Zero validation errors, including complete multi-destination sets. Ties abstain together.
    wrong = [p for (ids, p), r in zip(pred, valid, strict=True) if ids and ids != set(r["target"])]
    # Round up on validation so float32 and CPU float64 never split a boundary tie.
    return math.ceil(max(wrong, default=0.5) * 1000) / 1000


def fit(groups, valid, vbatch, variant, seed):
    torch.manual_seed(seed)
    rng = random.Random(seed)
    chosen = [rng.choice(group) for group in groups.values()]
    modes = [None] if variant == "no_aug" else [None, "dot", "jitter", "cut", "parallel", "cross"]
    samples = [encode(r, mode, rng) for mode in modes for r in chosen]
    rng.shuffle(samples)
    batches = [Batch(samples[i : i + 96]) for i in range(0, len(samples), 96)]
    net = Model(variant)
    assert sum(p.numel() for p in net.parameters()) < 20000
    opt = torch.optim.AdamW(net.parameters(), lr=0.008)
    for step in range(180):
        batch = batches[step % len(batches)]
        opt.zero_grad()
        ports, edges = net(batch)
        objective = loss(ports, batch.y) + 0.6 * loss(edges, batch.t)
        objective.backward()
        torch.nn.utils.clip_grad_norm_(net.parameters(), 2)
        opt.step()
    p, _, _ = predict(net, vbatch)
    return net, threshold(p, valid)


def save_model(folder, name, variant, net, cutoff):
    path = folder / (name + ".json")
    raw = json.dumps(
        {
            "version": VERSION,
            "variant": variant,
            "cutoff": cutoff,
            "state": {k: v.tolist() for k, v in net.state_dict().items()},
        },
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def load_model(path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError("checksum mismatch")
    data = json.loads(raw)
    if data["version"] != VERSION or data["variant"] not in VARIANTS or not 0.5 <= data["cutoff"] <= 1:
        raise ValueError("model contract")
    net = Model(data["variant"])
    state = {k: torch.tensor(v) for k, v in data["state"].items()}
    if not all(torch.isfinite(v).all() for v in state.values()):
        raise ValueError("invalid weights")
    net.load_state_dict(state)
    return net.eval(), data["cutoff"]


def reference(row, name, lead):
    strokes = nodes(row)
    if name == "geometry":
        return traverse(strokes, row["unit"])
    if name == "nearest":
        ranked = sorted((math.dist(s.mid, strokes[0].b), i) for i, s in enumerate(strokes) if s.kind == PORT)
        if len(ranked) > 1 and ranked[1][0] - ranked[0][0] < 1e-7 * row["unit"]:
            return set()
        return {ranked[0][1]}
    if not row["direction"]:
        return set()
    ids, features = row["direction"]
    result = compare_lead(lead, Field(tuple(range(len(ids))), features))
    if result["status"] == "single":
        return {ids[0]}
    return {ids[result["top_id"]]} if result["status"] == "suggested" else set()


def summarize(data, answers, unseen=None):
    counts = [0, 0, 0]
    for row, prediction in zip(data, answers, strict=True):
        if unseen is not None and row["shape"] in unseen:
            continue
        counts[2 if not prediction else int(prediction != set(row["target"]))] += 1
    return counts


def baseline(data):
    lead = bundled_model()
    return {
        name: [set() if "excluded" in r else reference(r, name, lead) for r in data]
        for name in ("nearest", "geometry", "direction")
    }


def train(root, folder):
    folder.mkdir(parents=True, exist_ok=False)
    training = list(rows(root, "train"))
    validation = list(rows(root, "val"))
    print(
        "validation references",
        {k: summarize(validation, v) for k, v in baseline(validation).items()},
        flush=True,
    )
    groups = deduplicate(training)
    valid = [r for r in validation if "excluded" not in r]
    vbatch = Batch([encode(r) for r in valid])
    files = {}
    for variant in VARIANTS:
        for seed in SEEDS:
            name = f"{variant}-{seed}"
            start = time.perf_counter()
            net, cutoff = fit(groups, valid, vbatch, variant, seed)
            files[name] = save_model(folder, name, variant, net, cutoff)
            loaded, t = load_model(folder / (name + ".json"), files[name])
            predictions, _, _ = predict(loaded, vbatch)
            print(
                name,
                sum(p.numel() for p in net.parameters()),
                t,
                summarize(valid, [ids if c > t else set() for ids, c in predictions]),
                round(time.perf_counter() - start, 2),
                flush=True,
            )
    manifest = {
        "files": files,
        "shapes": sorted({r["shape"] for r in training}),
        "inputs": {
            s: sha256((root / (s + ".jsonl")).read_bytes()).hexdigest() for s in ("train", "val", "A", "B")
        },
    }
    (folder / "frozen.json").write_text(json.dumps(manifest), encoding="utf8")


def interval(data, a, b):
    """Paired project bootstrap of the difference in solved counts."""
    grouped = Counter()
    for r, x, y in zip(data, a, b, strict=True):
        expected = set(r.get("target", []))
        grouped[r["project"]] += int(bool(x) and x == expected) - int(bool(y) and y == expected)
    values = list(grouped.values())
    draws = np.random.default_rng(3307).choice(values, size=(20000, len(values)), replace=True)
    return [sum(values), *np.percentile(draws.sum(axis=1), [2.5, 97.5]).tolist()]


def evaluate(data, folder, manifest):
    from scipy.stats import beta

    seen = set(manifest["shapes"])
    answers = baseline(data)
    valid = [r for r in data if "excluded" not in r]
    batch = Batch([encode(r) for r in valid])
    detail = {}
    for name, digest in manifest["files"].items():
        model, t = load_model(folder / (name + ".json"), digest)
        start = time.perf_counter()
        pred, edge, actual = predict(model, batch)
        elapsed = time.perf_counter() - start
        calls = iter(pred)
        raw, selected, errors = [], [], []
        for r in data:
            ids, confidence = (set(), 0.0) if "excluded" in r else next(calls)
            raw.append(ids)
            choice = ids if confidence > t else set()
            selected.append(choice)
            if choice and choice != set(r["target"]):
                ss = nodes(r)
                errors.append(
                    {
                        "project": r["project"],
                        "file": r["file"],
                        "wire": r["root"][0],
                        "predicted": [ss[i].mid for i in sorted(choice)],
                        "expected": [ss[i].mid for i in r["target"]],
                        "confidence": confidence,
                    }
                )
        answers[name] = selected
        n = sum(map(bool, selected))
        k = len(errors)
        upper = float(beta.ppf(0.95, k + 1, n - k)) if n > k else 1.0
        detail[name] = {
            "raw": summarize(data, raw),
            "cutoff": t,
            "errors": errors,
            "upper95": upper if n else None,
            "ms": round(elapsed * 1000, 3),
            "joints": np.bincount(2 * actual + edge, minlength=4).tolist(),
        }
    scores = {
        k: {"total": summarize(data, v), "unseen": summarize(data, v, seen)} for k, v in answers.items()
    }
    for seed in SEEDS:
        name = f"graph-{seed}"
        best = max(
            ["nearest", "geometry", f"linear-{seed}", "direction"], key=lambda k: scores[k]["total"][0]
        )
        detail[name].update(best=best, delta=interval(data, answers[name], answers[best]))
    return {
        "records": len(data),
        "projects": len({r["project"] for r in data}),
        "labeled": len(valid),
        "unseen": sum(r["shape"] not in seen for r in data),
        "scores": scores,
        "detail": detail,
    }


def test_once(root, folder):
    manifest = json.loads((folder / "frozen.json").read_text(encoding="utf8"))
    for s, digest in manifest["inputs"].items():
        if sha256((root / (s + ".jsonl")).read_bytes()).hexdigest() != digest:
            raise ValueError("split changed")
    for k, digest in manifest["files"].items():
        load_model(folder / (k + ".json"), digest)
    output = folder / "test.jsonl"
    with output.open("x", encoding="utf8") as f:
        for s in ("A", "B"):
            result = evaluate(list(rows(root, s)), folder, manifest)
            print(json.dumps(dict(split=s, **result), allow_nan=False), file=f, flush=True)
            print(s, result["scores"], flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("task", choices=["train", "test"])
    parser.add_argument("corpus", type=Path)
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    torch.set_num_threads(2)
    (train if args.task == "train" else test_once)(args.corpus, args.folder)
