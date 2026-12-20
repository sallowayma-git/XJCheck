"""Score frozen models. Development A/B and leave-family-out results stay separate."""
import argparse
from collections import Counter, defaultdict
import gzip
import json
from pathlib import Path

import torch

from .path_examples import signature
from .path_model import load, decide
from .path_train import Selector, predict_all, read_rows

METHODS = ("nearest", "cheapest", "safe", "network")


def score(rows, *, removed=False):
    correct, wrong = Counter(), Counter()
    for r in rows:
        for method, answer in r["deleted" if removed else "answers"].items():
            if answer is None:
                continue
            # Equality, not membership. A partial answer is an error.
            if not removed and [answer] == r["targets"]:
                correct[method] += 1
            else:
                wrong[method] += 1
    return dict(leads=len(rows), projects=len({r["project"] for r in rows}),
                shapes=len({signature(r["gone"]) if removed else r["shape"] for r in rows}),
                methods={k: dict(correct=correct[k], wrong=wrong[k], refused=len(rows)-correct[k]-wrong[k])
                         for k in METHODS})


def compare(field, safe, answer):
    cheapest = field["cheapest"]
    return dict(nearest=field["nearest"], cheapest=cheapest,
                safe=cheapest if field["group"] in safe else None, network=answer)


def measure(rows, folder, manifest, fold):
    config = manifest[fold]
    weights = load(folder / (fold + ".json"), config["sha256"])
    if not weights:
        raise ValueError("Unusable model: " + fold)
    models = []
    for params in weights["models"]:
        model = Selector()
        model.load_state_dict({k: torch.tensor(v) for k, v in params.items()})
        models.append(model.eval())
    for key, dest in (("field", "answers"), ("gone", "deleted")):
        subset = [r for r in rows if r[key] is not None and (key == "field" or r["kind"] in ("loggen", "real"))]
        answers = predict_all(models, subset, key=key, threshold=config["threshold"])
        for r, answer in zip(subset, answers, strict=True):
            field = r[key]
            if r["kind"] != "loggen":
                prediction = decide(weights, field)
                if prediction["answer"] != answer:
                    raise AssertionError("Pure Python differs from batched inference")
                r[dest + "_votes"] = prediction
            r[dest] = compare(field, config["safe"], answer)
            r["model"] = fold


def report(rows):
    real = [r for r in rows if r["kind"] == "real"]
    logged = [r for r in rows if r["kind"] == "loggen"]
    return dict(single=score([r for r in real if len(r["targets"]) == 1]),
                multiple=score([r for r in real if len(r["targets"]) > 1]),
                deleted=score(logged, removed=True),
                deleted_hard=score([r for r in logged if r["difficulty"] != "ordinary"], removed=True),
                deleted_real=score(real, removed=True),
                unnumbered=score([r for r in rows if r["kind"] == "unnumbered"]))


def retained(baseline):
    for file in baseline.glob("*.json.gz"):
        with gzip.open(file, "rt", encoding="utf8") as stream:
            project = json.load(stream)
        for row in project["items"]:
            if row["state"] == "automatic" and row["candidate_decision"].get("lead", {}).get("version"):
                yield project["project"], row["item_id"]


def deduplicate(rows):
    # Reserve cross-group copies for the group that cannot train. Do not
    # inflate the score by counting the training copy again as a holdout.
    priority = {"train": 3, "val": 2, "A": 1, "B": 0}
    group = {}
    for r in rows:
        key = (priority[r["split"]], r["family"])
        group[r["sha"]] = min(key, group.get(r["sha"], key))
    return [r for r in rows if (priority[r["split"]], r["family"]) == group[r["sha"]]]


def evaluate(fields, frozen, baseline, out):
    rows = deduplicate(read_rows(fields))
    existing = set(retained(baseline))
    prior = [r for r in rows if r["kind"] == "previous" and (r["project"], r["item"]) in existing]
    assert len(prior) == len(existing) == 499
    folds = defaultdict(list)
    for r in rows:
        if r["kind"] == "previous":
            continue
        fold = r["family"] if r["split"] in ("train", "val") else "fixed"
        folds[fold].append(r)
    manifest = json.loads((frozen / "manifest.json").read_text(encoding="utf8"))
    measure(prior, frozen, manifest, "fixed")
    for fold, subset in folds.items():
        measure(subset, frozen, manifest, fold)
    write_results(rows, prior, out)


def write_results(rows, prior, out):
    eligible = [r for r in rows if r["kind"] != "previous"]
    results = dict(previous=score(prior), cross_validation=report(eligible),
                   development={part: report([r for r in eligible if r["split"] == part]) for part in ("A", "B")},
                   families={fam: report([r for r in eligible if r["family"] == fam])
                             for fam in sorted({r["family"] for r in eligible})})
    cv = results["cross_validation"]
    def net(name):
        return cv[name]["methods"]["network"]
    results["checks"] = dict(no_wrong=not (net("single")["wrong"] or net("multiple")["wrong"]),
                             beats_safe=net("single")["correct"] > cv["single"]["methods"]["safe"]["correct"],
                             deletion=net("deleted")["wrong"] <= .005 * cv["deleted"]["leads"],
                             unnumbered=cv["unnumbered"]["leads"] == 80 and not net("unnumbered")["wrong"],
                             preserves_499=results["previous"]["methods"]["network"]["correct"] == 499)
    results["new_drawings_tested"] = False
    out.mkdir(exist_ok=True, parents=True)
    (out / "evaluation.json").write_text(json.dumps(results, indent=2), encoding="utf8")
    with gzip.open(out / "predictions.jsonl.gz", "wt", encoding="utf8") as f:
        for r in prior + eligible:
            if r["kind"] == "loggen":
                r = {k: v for k, v in r.items() if k not in ("field", "gone")}
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(results["checks"], results["previous"], cv, sep="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for arg in ("fields", "frozen", "baseline", "out"):
        parser.add_argument(arg, type=Path)
    torch.set_num_threads(1)
    evaluate(**vars(parser.parse_args()))
