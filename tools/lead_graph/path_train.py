"""Offline training and cabinet holdouts. Never used in the desktop runtime."""
import argparse
from collections import defaultdict, Counter
from hashlib import sha256
import json
from pathlib import Path
import random

import torch
from torch import nn

from .path_model import FEATURES, WIDTH, SEEDS, PARAMETERS, consensus


class Selector(nn.Module):
    def __init__(self):
        super().__init__()
        self.encode = nn.Linear(FEATURES, WIDTH)
        self.combine = nn.Linear(3 * WIDTH, WIDTH)
        self.score = nn.Linear(WIDTH, 1)
        self.refuse = nn.Linear(2 * WIDTH, 1)

    def forward(self, x, mask):
        hidden = self.encode(x).relu()
        active = hidden.masked_fill(~mask.unsqueeze(-1), 0.)
        mean = active.sum(1) / mask.sum(1, keepdim=True).clamp_min(1)
        pool = torch.cat((active.amax(1), mean), dim=-1)
        combined = torch.cat((hidden, pool[:, None].expand(-1, x.size(1), -1)), dim=-1)
        scores = self.score(self.combine(combined).relu()).squeeze(-1)
        return torch.cat((scores.masked_fill(~mask, -1.e6), self.refuse(pool)), dim=1)


def pack(fields):
    width = max(1, max(len(f["features"]) for f in fields))
    x = torch.zeros(len(fields), width, FEATURES)
    mask = torch.zeros(len(fields), width, dtype=torch.bool)
    for i, f in enumerate(fields):
        n = len(f["features"])
        if n:
            x[i, :n] = torch.tensor(f["features"])
            mask[i, :n] = True
    return x, mask


def training_pool(rows):
    # Each distinct shape gets one vote per epoch. Non-singleton targets
    # cannot be represented by one output; supervise explicit abstention.
    groups = defaultdict(list)
    examples, answers = [], []
    for row in rows:
        field, targets = row["field"], row["targets"]
        if not field["features"]:
            continue
        groups[row["difficulty"], row["shape"]].append(len(examples))
        examples.extend((field, row["gone"]))
        answer = -1
        if len(targets) == 1 and targets[0] in field["ids"]:
            index = field["ids"].index(targets[0])
            if field["features"][index][0]:
                answer = index
        answers.extend((answer, -1))
    hard = [g for (d, _), g in groups.items() if d != "ordinary"]
    easy = [g for (d, _), g in groups.items() if d == "ordinary"]
    x, mask = pack(examples)
    y = torch.tensor([x.size(1) if a == -1 else a for a in answers])
    return x, mask, y, hard, easy


def train(seed, pool):
    torch.manual_seed(seed)
    rng = random.Random(seed)
    x, mask, y, hard, easy = pool
    model = Selector()
    optimizer = torch.optim.AdamW(model.parameters(), lr=.004, weight_decay=.001)
    for _ in range(140):
        batch = hard + rng.sample(easy, min(len(easy), len(hard)))
        ids = [rng.choice(group) + int(rng.random() < .3) for group in batch]
        rng.shuffle(ids)
        for start in range(0, len(ids), 128):
            ix = ids[start:start + 128]
            loss = nn.functional.cross_entropy(model(x[ix], mask[ix]), y[ix])
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
    return model.eval()


@torch.no_grad()
def predict_all(models, rows, key="field", threshold=.97):
    for start in range(0, len(rows), 256):
        batch = rows[start:start+256]
        fields = [r[key] for r in batch]
        x, mask = pack(fields)
        votes = []
        for model in models:
            p, i = model(x, mask).softmax(1).max(1)
            votes.append([(k if k < x.size(1) else None, v) for k, v in zip(i.tolist(), p.tolist())])
        for f, choices in zip(fields, zip(*votes)):
            yield consensus(f, choices, threshold) if f["features"] else None


def read_rows(folder):
    rows = []
    for f in sorted(folder.glob("*.jsonl")):
        with f.open(encoding="utf8") as stream:
            rows.extend(json.loads(line) for line in stream)
    return rows


def partitions(rows, held):
    # The four prescribed families alone supply model examples. On the
    # GJ-74 fold reserve GJ-80 for calibration instead. Protect the entire
    # held family, even when its drawing was copied into a training project.
    calibration = "GJ-80" if held == "GJ-74" else "GJ-74"
    blocked = {r["sha"] for r in rows if r["family"] == held or r["split"] in ("A", "B")}
    available = [r for r in rows if r["kind"] == "loggen" and r["sha"] not in blocked]
    valid = [r for r in available if r["family"] == calibration]
    val_sha = {r["sha"] for r in valid}
    train_rows = [r for r in available if r["split"] == "train" and r["sha"] not in val_sha]
    assert train_rows and valid
    assert not {r["sha"] for r in train_rows}.intersection(blocked | val_sha)
    return train_rows, valid


def safe_groups(train_rows, valid):
    def groups(rows):
        seen = defaultdict(set)
        for r in rows:
            field = r["field"]
            if field["cheapest"] is not None and len(r["targets"]) == 1:
                seen[tuple(field["group"])].add([field["cheapest"]] == r["targets"])
        return {k for k, results in seen.items() if results == {True}}
    return groups(train_rows) & groups(valid)


def freeze(rows, folder, held):
    train_rows, valid = partitions(rows, held)
    pool = training_pool(train_rows)
    models = [train(seed, pool) for seed in SEEDS]
    assert sum(p.numel() for m in models for p in m.parameters()) == PARAMETERS <= 20000
    # Calibration never sees the held-out family. Pick the least restrictive
    # predeclared confidence with no incorrect validation answers.
    for threshold in (.95, .97, .99, .995, .999):
        answers = predict_all(models, valid, threshold=threshold)
        if all(a is None or [a] == r["targets"] for a, r in zip(answers, valid)):
            break
    else:
        raise ValueError("No threshold passes calibration")
    blob = dict(seeds=SEEDS, threshold=threshold,
                models=[{k: t.tolist() for k, t in m.state_dict().items()} for m in models])
    target = folder / (held + ".json")
    target.write_text(json.dumps(blob, separators=(",", ":"), allow_nan=False), encoding="utf8")
    digest = sha256(target.read_bytes()).hexdigest()
    meta = dict(sha256=digest, threshold=threshold, parameters=PARAMETERS, safe=sorted(safe_groups(train_rows, valid)),
                train=len(train_rows), validation=len(valid), hard_shapes=len(pool[3]), ordinary_shapes=len(pool[4]),
                training_projects=len({r["project"] for r in train_rows}),
                training_cases=dict(Counter(r["difficulty"] for r in train_rows)))
    print(held, meta, flush=True)
    return meta


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("fields", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    torch.set_num_threads(1)
    examples = read_rows(args.fields)
    args.out.mkdir(exist_ok=True, parents=True)
    manifest = {}
    for fold in ["fixed", "GJ-74", "GJ-75", "GJ-76", "GJ-80", "GJ-85"]:
        manifest[fold] = freeze(examples, args.out, fold)
    (args.out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf8")
