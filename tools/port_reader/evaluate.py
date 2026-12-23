"""Held-out-family accuracy against hand rules, selective accuracy, unseen symbols and full identity.

``python -m tools.port_reader.evaluate --data <dir> --folds <json> --pred <dir> [--seeds 1 2]``

Folds without predictions for every seed are left out. Tables of single texts use the first seed; full identity
answers only where all seeds read the same texts, with the lowest of their confidences. The tuned hand rule
needs no predictions: per fold it takes the best of its settings on the other families.
"""

import argparse
import itertools
import pickle
import re
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from pathlib import Path

import numpy as np

from dwg_audit.audit.port_features import (
    CLOSER_PORT, DEVICE_PATTERN, FROM_CENTRE, FROM_PORT, NAME_PATTERNS, PATTERN_FEATURES, TEXTS,
)

from .dataset import (
    NONE, TERMINALS, UNLABELLED, load_arrays, load_project_arrays, name_variants, read_folds, stored_indexes,
)

CATEGORIES = ("端子", "装置端子", "内部元件", "接插件", "线圈")
# Weight of the symbol centre against the port, penalty below the centre, penalty when another port is closer,
# preference for full names.
RULE_SETTINGS = list(itertools.product((0, .5, 1), (0, 1, 3), (0, 1, 3, 8), (0, 1, 3)))


def compose_identity(name, owner):
    """Device label plus printed number; a bare number without a device is marked incomplete with "?"."""
    if not name:
        return ""
    if owner and not name.startswith(owner):
        return owner + name
    return "?" + name if re.fullmatch(r"\d+", name) else name


def _has_pattern(patterns, columns):
    return np.any([patterns[..., column] > 0 for column in columns], axis=0)


def tuned_rule(features, mask, setting):
    """The slot a distance rule with the given setting picks for each row, -1 where no text looks like a name."""
    centre_weight, below, closer, full_name = setting
    near = features[:, :TEXTS]
    patterns = near[:, :, -PATTERN_FEATURES:]
    named = _has_pattern(patterns, NAME_PATTERNS)
    unscaled = lambda v: np.sign(v) * (np.expm1(np.abs(v) * 2))
    from_port, from_centre = unscaled(near[:, :, FROM_PORT]), unscaled(near[:, :, FROM_CENTRE])
    cost = (np.hypot(from_port[..., 0], from_port[..., 1]) * (1 - centre_weight)
            + np.hypot(from_centre[..., 0], from_centre[..., 1]) * centre_weight)
    cost = (cost + below * (from_centre[..., 1] < 0) + closer * (near[:, :, CLOSER_PORT] < 0)
            - full_name * _has_pattern(patterns, NAME_PATTERNS[1:]))
    cost[~(named & mask[:, :TEXTS])] = 1e9
    slot = cost.argmin(1)
    slot[cost.min(1) > 1e8] = -1
    return slot


def _score_settings(data, index):
    """(terminal rows with a candidate name, rows each rule setting reads right) of one project."""
    arrays = load_project_arrays(data, index)
    name = arrays["y"][:, 0]
    keep = np.array([row[4] in TERMINALS for row in arrays["m"]], bool) & (name >= 0)
    if not keep.any():
        return index, 0, np.zeros(len(RULE_SETTINGS))
    texts = [row for row, kept in zip(arrays["tx"], keep) if kept]
    features, mask, name = arrays["f"][keep], arrays["mk"][keep], name[keep]
    right = [sum(j >= 0 and row[j] == row[k] for j, k, row in zip(tuned_rule(features, mask, setting), name, texts))
             for setting in RULE_SETTINGS]
    return index, len(name), np.array(right, float)


def evaluate_tuned_rule(data, folds, workers=4):
    """Per fold (setting, right, rows), the setting chosen on the other projects only."""
    with ProcessPoolExecutor(workers) as pool:
        scores = {i: (count, right) for i, count, right in
                  pool.map(partial(_score_settings, data), stored_indexes(data))}
    result = []
    for fold in folds:
        best = int(sum(right for i, (_, right) in scores.items() if i not in fold).argmax())
        result.append((RULE_SETTINGS[best], int(sum(scores[i][1][best] for i in fold)),
                       sum(scores[i][0] for i in fold)))
    return result


def fold_rows(data, fold, held_out, predictions):
    """One record per held-out port, with the answers of the net and of the nearest-text rules."""
    arrays = load_arrays(data, held_out)
    seen = {row[3] for i in stored_indexes(data) if i not in held_out for row in load_project_arrays(data, i)["m"]}
    width = arrays["f"].shape[1]
    rows = []
    for a, (true_name, true_owner, true_kind) in enumerate(arrays["y"]):
        texts = arrays["tx"][a]
        text = lambda slot: texts[slot] if slot is not None and slot < len(texts) else None
        read = [(int(name[a].argmax()), float(name[a].max()), int(owner[a].argmax()), float(owner[a].max()),
                 int(kind[a].argmax()), float(kind[a].max())) for name, owner, kind in predictions]
        name_slot, name_conf, owner_slot, owner_conf, kind, kind_conf = read[0]
        same = len({(text(r[0]), text(r[2]) if re.fullmatch(r"\d+", text(r[0]) or "") else 0) for r in read}) == 1

        patterns = arrays["f"][a, :, -PATTERN_FEATURES:]
        near = patterns[:min(TEXTS, len(texts))]
        names = np.where(_has_pattern(near, NAME_PATTERNS))[0]
        devices = [j for j in range(len(texts)) if patterns[j, DEVICE_PATTERN]]
        simple = compose_identity(text(names[0]), text(devices[0]) if devices else None) if len(names) else ""

        _, sheet, port_id, definition, category, status, in_scope, identity, point = arrays["m"][a]
        true_slot = None if true_name == UNLABELLED else width if true_name < 0 else true_name
        true_text = text(true_slot) if true_slot is not None else None
        rows.append(dict(
            fold=fold, project=arrays["m"][a][0], sheet=sheet, port_id=port_id, definition=definition,
            category=category, status=status, in_scope=in_scope, point=point, identity=identity,
            new=definition not in seen,
            true=true_slot, true_text=true_text, net=text(name_slot), conf=name_conf,
            nearest=text(names[0] if len(names) else width), kind=int(true_kind), net_kind=kind, kind_conf=kind_conf,
            owner=text(true_owner) if true_owner >= 0 else None if true_owner == NONE else "?",
            net_owner=text(owner_slot), net_identity=compose_identity(text(name_slot), text(owner_slot)),
            identity_conf=min(min(r[1], r[3]) for r in read) if same else 0, simple_identity=simple))
    return rows


def report_texts(rows):
    def score(part, key):
        right = sum(r[key] == r["true_text"] for r in part)
        return f"{right}/{len(part)}={right / max(1, len(part)):.2%}"

    labelled = [r for r in rows if r["true"] is not None]
    for category in CATEGORIES:
        part = [r for r in labelled if r["category"] == category]
        new = [r for r in part if r["new"]]
        print(category, "net", score(part, "net"), "nearest", score(part, "nearest"),
              "| unseen definitions: net", score(new, "net"), "nearest", score(new, "nearest"))
    terminals = [r for r in labelled if r["category"] in TERMINALS]
    for fold in sorted({r["fold"] for r in rows}):
        part = [r for r in terminals if r["fold"] == fold]
        print("fold", fold, "net", score(part, "net"), "nearest", score(part, "nearest"))
    print("selective, terminal names")
    for level in (.5, .8, .9, .95, .99, .999):
        part = [r for r in terminals if r["conf"] >= level and r["net"]]
        print("conf>=", level, f"answered {len(part) / len(terminals):.1%}",
              "wrong", sum(r["net"] != r["true_text"] for r in part))
    print("wrong at >.95", Counter((r["true_text"], r["net"]) for r in terminals
                                   if r["net"] != r["true_text"] and r["conf"] > .95).most_common(12))
    kinds = [r for r in rows if r["kind"] >= 0]
    print("kind (true, read)", Counter((r["kind"], r["net_kind"]) for r in kinds))
    internal = [r for r in kinds if r["net_kind"] == 2 and r["kind_conf"] > .99]
    print("internal precision@.99", sum(r["kind"] == 2 for r in internal), len(internal))
    owned = [r for r in rows if r["owner"] not in ("?", None)]
    print("owner", sum(r["owner"] == r["net_owner"] for r in owned), len(owned))


def report_identities(rows):
    same = lambda a, b: bool(name_variants(a) & name_variants(b))
    terminals = [r for r in rows if r["identity"] and r["category"] in TERMINALS]
    for category in TERMINALS:
        part = [r for r in terminals if r["category"] == category]
        print(category, len(part), "full identity: net",
              f"{sum(same(r['net_identity'], r['identity']) for r in part) / max(1, len(part)):.2%}", "simple rule",
              f"{sum(same(r['simple_identity'], r['identity']) for r in part) / max(1, len(part)):.2%}")
    for level in (.5, .9, .95, .99, .995):
        part = [r for r in terminals if r["identity_conf"] >= level and r["net_identity"]]
        print("conf>=", level, f"answered {len(part) / max(1, len(terminals)):.1%}",
              "wrong", sum(not same(r["net_identity"], r["identity"]) for r in part), "of", len(part))
    differ = [r for r in terminals if r["identity_conf"] >= .99 and r["net_identity"]
              and not same(r["net_identity"], r["identity"])]
    print("disagree with record at .99", len(differ),
          Counter((r["identity"], r["net_identity"], r["project"]) for r in differ).most_common(25))
    unnamed = [r for r in rows if not r["identity"] and r["in_scope"]]
    confident = [r for r in unnamed if r["identity_conf"] >= .9 and r["net_identity"]]
    print("no recorded name", len(unnamed), "net names at .9", len(confident),
          Counter(r["category"] for r in confident))


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--data", required=True)
    parser.add_argument("--folds", required=True)
    parser.add_argument("--pred", required=True)
    parser.add_argument("--seeds", type=int, nargs="+", default=[1])
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    folds = read_folds(args.folds)
    rows = []
    for fold, held_out in enumerate(folds):
        files = [Path(args.pred) / f"pred{fold}_{seed}.pkl" for seed in args.seeds]
        if not all(file.exists() for file in files):
            continue
        predictions = []
        for file in files:
            with open(file, "rb") as stream:
                predictions.append(pickle.load(stream))
        rows += fold_rows(args.data, fold, held_out, predictions)
    if rows:
        report_texts(rows)
        report_identities(rows)
    rule = evaluate_tuned_rule(args.data, folds, args.workers)
    for setting, right, count in rule:
        print("tuned hand rule", setting, f"{right / max(1, count):.2%}")
    right, count = sum(r[1] for r in rule), sum(r[2] for r in rule)
    print(f"tuned hand rule {right / max(1, count):.2%} {count - right} wrong of {count}")


if __name__ == "__main__":
    main()
