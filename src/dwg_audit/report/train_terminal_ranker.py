"""Train the optional CPU ranker offline from disjoint projects' CAD references.

Run with python -m dwg_audit.report.train_terminal_ranker --help. Only the
generated, checksummed numeric weights ship. Human reviews, model suggestions,
audit outcomes and machine prelabels are deliberately outside this dataset.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pyarrow.parquet as pq

from dwg_audit.terminal_label_ranker import (
    EXACT, FEATURES, SCHEMA, SUPERVISION, bundled_model, comparable, decode_model, label_windows, view_scores,
)


def windows_from_findings(path):
    def records(name, encoded=()):
        for item in pq.read_table(path / (name + ".parquet")).to_pylist():
            for key in encoded:
                if isinstance(item[key], str):
                    item[key] = json.loads(item[key])
            yield SimpleNamespace(**item)

    summary = json.loads((path / "findings.json").read_text(encoding="utf-8"))
    if summary.get("analysis_status") != "COMPLETE" or summary.get("incomplete_page_count"):
        raise ValueError(f"Use a complete extraction at {path}")
    ports = list(records("sw_ports", ("validation", "label", "pin", "wire_contacts", "reason_codes")))
    projects = {p.project_id for p in ports}
    if len(projects) != 1 or summary["project_id"] not in projects:
        raise ValueError(f"Expected one populated project at {path}")
    symbols = list(records("sw_symbols", ("validation", "pin_texts")))
    native_refs = {}
    for symbol in symbols:
        if symbol.category not in ("端子", "装置端子") or symbol.instance_path != "/" + symbol.insert_handle:
            continue
        raw = symbol.validation.get("terminal_evidence")
        key = symbol.file_id, symbol.sheet_id, symbol.insert_handle
        if not raw or key in native_refs:
            raise ValueError(f"Missing or duplicate terminal evidence at {path}. Re-extract the project.")
        actual = {k: v for k, v in symbol.pin_texts.items() if raw["pin_references"].get(k) == "reciprocal"}
        native_refs[key] = dict(raw, pin_texts=actual)
    if any((p.file_id, p.sheet_id, p.insert_handle) not in native_refs for p in ports
           if p.category in ("端子", "装置端子") and p.instance_path == "/" + p.insert_handle):
        raise ValueError(f"Unmatched terminal instance at {path}")
    fingerprints = {s.file_id: s.sha256 for s in records("source_files") if s.ext.lower() == ".dwg"}
    # Saved LineEntity endpoints are 2D. Recover the same z guard as the live
    # reader from source primitive endpoints before deriving supervision.
    nonplanar = set()
    primitives = pq.read_table(path / "primitive_segments.parquet",
        columns=["file_id", "entity_handle", "world_geometry_json"],
        filters=[("source_entity_type", "=", "LINE"), ("nested_path", "=", "")])
    for row in primitives.to_pylist():
        geom = json.loads(row["world_geometry_json"])
        if any(abs(geom[k][2]) > EXACT for k in ("start", "end")):
            nonplanar.add((row["file_id"], row["entity_handle"]))
    groups = list(label_windows(ports, records("texts"), records("lines"), nonplanar=nonplanar,
                                symbols=symbols, native_refs=native_refs))
    hashes = set(fingerprints.values())
    if not groups or not all(hashes) or any(g.file_id not in fingerprints for g in groups):
        raise ValueError(f"Empty groups or missing source fingerprint at {path}")
    return projects.pop(), hashes, groups


def usable(group):
    # A partial instance, including a proven local pin with no equipment
    # identity, is available for review but cannot supervise the model.
    return (comparable(group) and not group.local_pin and not group.shared_display
            and not group.symbol_display)


def _signature(group, digits=4):
    # The same relative layout can recur under different handles, values or
    # filenames. Report results on unseen shapes separately from the full set.
    return tuple(sorted(tuple(round(x, digits) for x in f) for f in group.features))


def training_examples(groups):
    """Limit template repetition and quarantine contradictory supervision.

    Repeated symbols can appear thousands of times with different numbers.
    Equal geometry and character shapes contribute at most one example; a
    layout that has two different correct choices cannot teach a preference.
    """
    layouts = {}
    ambiguous = set()
    for group in groups:
        if not usable(group):
            continue
        signature = _signature(group)
        positive = tuple(round(x, 4) for x in group.features[group.target])
        previous, _ = layouts.setdefault(signature, (positive, group))
        if positive != previous or signature.count(positive) > 1:
            ambiguous.add(signature)
    return [g for key, (_, g) in layouts.items() if key not in ambiguous], len(ambiguous)


_COLUMN = {name: index for index, name in enumerate(FEATURES)}


def _centered_example(group):
    """Represent the same printed labels with their attachment at the centre.

    In dense rows a right/left attachment can be closer to the next symbol.
    Only change how the text is anchored. The already normalised centre and
    competitor distances use the same units and cap as the attachment fields.
    Keep the same text boxes, leads, alternative set and CAD target.
    """
    def centered(row):
        values = list(row)
        for origin in ("insert", "pins"):
            own = row[_COLUMN[f"{origin}_distance"]]
            other = row[_COLUMN[f"other_{origin}_distance"]]
            values[_COLUMN[f"attachment_{origin}_distance"]] = own
            values[_COLUMN[f"attachment_other_{origin}"]] = other
            values[_COLUMN[f"attachment_{origin}_margin"]] = own - other
        return tuple(values)

    return replace(
        group,
        labels=tuple(replace(label, attachment=label.center) for label in group.labels),
        features=tuple(map(centered, group.features)),
        other_views=tuple(replace(view, features=tuple(map(centered, view.features))) for view in group.other_views),
    )


def augmented_training_examples(groups):
    """Add at most one centred variant per verified, unique training layout."""
    groups = [g for g in groups if usable(g)]
    originals, conflicts = training_examples(groups)
    # Never overwrite a real layout or reintroduce one quarantined above.
    occupied = {_signature(g) for g in groups}
    variants = (_centered_example(g) for g in originals)
    additional, ambiguous = training_examples(g for g in variants if _signature(g) not in occupied)
    return originals + additional, dict(train_layouts=len(originals), excluded_layouts=conflicts,
                                       centered_variants=len(additional), excluded_variants=ambiguous)


def check_families(splits, root):
    """With a collection root, each child directory is one design family."""
    assignments, by_project = {}, {}
    for index, folders in enumerate(splits):
        for path in folders:
            summary = json.loads((path / "findings.json").read_text(encoding="utf-8"))
            relative = Path(summary["input_root"]).resolve().relative_to(root.resolve())
            if not relative.parts:
                raise ValueError(f"Expected a family below {root}")
            family = relative.parts[0].casefold()
            if assignments.setdefault(family, index) != index:
                raise ValueError(f"Design family appears in multiple splits: {family}")
            by_project[path] = family
    return by_project


def read_splits(splits, *, training_projects=None):
    seen_projects, seen_sources = set(), set()
    result = []
    for folders in splits:
        groups = []
        split_projects = set()
        for path in folders:
            project, sources, windows = windows_from_findings(path)
            if project in seen_projects or sources & seen_sources:
                raise ValueError("Duplicate project or source drawing across input datasets")
            # Different variants of one cabinet can share the project title.
            # Keep the whole family in one split; still reject copied drawings.
            split_projects.add(project)
            seen_sources.update(sources)
            groups.extend(windows)
            if not result and training_projects is not None:
                training_projects[path] = windows
        seen_projects.update(split_projects)
        if not any(map(usable, groups)):
            raise ValueError("Each split must have nonempty comparison groups")
        result.append(groups)
    return result


def _batch(groups):
    lengths = [len(g.features) for g in groups]
    starts = np.cumsum([0, *lengths[:-1]])
    owners = np.repeat(np.arange(len(groups)), lengths)
    x = np.concatenate([np.asarray(g.features) for g in groups])
    targets = starts + np.array([g.target for g in groups])
    return x, starts, owners, targets


def _loss(params, batch, gradient=False):
    """Mean listwise cross-entropy, with one softmax per complete window."""
    x, starts, owners, targets = batch
    hidden, bias, out = params
    activation = np.tanh(x @ hidden.T + bias)
    logits = activation @ out
    centered = logits - np.maximum.reduceat(logits, starts)[owners]
    exp = np.exp(centered)
    denom = np.add.reduceat(exp, starts)
    loss = float(np.mean(np.log(denom) - centered[targets]))
    if not gradient:
        return loss
    delta = exp / denom[owners]
    delta[targets] -= 1
    delta /= len(targets)
    dy = delta[:, None] * out * (1 - activation ** 2)
    return loss, [dy.T @ x, dy.sum(axis=0), activation.T @ delta]


def fit(train, validation, *, seed=1729, width=12, epochs=80):
    return fit_network(train, validation, seed=seed, width=width, epochs=epochs,
                       schema=SCHEMA, features=FEATURES, supervision=SUPERVISION, prefix="TLR-3.")


def fit_network(train, validation, *, seed, width, epochs, schema, features, supervision, prefix):
    if not train or not validation:
        raise ValueError("Need unambiguous examples for training and validation")
    rng = np.random.default_rng(seed)
    params = [rng.normal(0, .3, (width, len(features))), np.zeros(width), rng.normal(0, .3, width)]
    m, v = [[np.zeros_like(p) for p in params] for _ in range(2)]
    validation_batch = _batch(validation)
    best_loss, best, step, best_epoch = float("inf"), None, 0, 0
    for epoch in range(1, epochs + 1):
        permutation = rng.permutation(len(train))
        for start in range(0, len(train), 128):
            batch = _batch([train[i] for i in permutation[start:start + 128]])
            _, grads = _loss(params, batch, gradient=True)
            step += 1
            for i, (param, grad) in enumerate(zip(params, grads)):
                m[i] = .9 * m[i] + .1 * grad
                v[i] = .999 * v[i] + .001 * grad ** 2
                param -= .012 * (m[i] / (1 - .9 ** step)) / (np.sqrt(v[i] / (1 - .999 ** step)) + 1e-8)
        current = _loss(params, validation_batch)
        if current < best_loss:
            best_loss, best, best_epoch = current, [p.copy() for p in params], epoch
        if epoch - best_epoch >= 8:
            break
    hidden, bias, out = [p.round(8).tolist() for p in best]
    version = sha256(json.dumps([hidden, bias, out]).encode()).hexdigest()[:8]
    return dict(schema=schema, supervision=supervision, features=list(features), version=prefix + version,
                hidden=hidden, bias=bias, out=out, train_groups=len(train), selected_epoch=best_epoch)


def evaluate(groups, model):
    counts = Counter()
    for g in groups:
        counts["anchors"] += 1
        if g.target is None:
            counts["missing"] += 1
        elif not usable(g):
            counts["single" if len(g.features) == 1 else "excluded"] += 1
        else:
            counts["groups"] += 1
            individual, combined = view_scores(model, g)
            for name, scores in (("nearest", [-f[5] for f in g.features]),
                                 ("network", individual), ("combined", combined)):
                # Neither a tie nor a skipped score is a correct top-1 result.
                rank = sum(s >= scores[g.target] - 1e-6 for s in scores)
                counts[name + "_top1"] += int(rank == 1)
                counts[name + "_rr"] += 1 / rank
    n = counts["groups"]
    return dict(anchors=counts["anchors"], missing=counts["missing"], single=counts["single"],
                excluded=counts["excluded"], groups=n, **{
                    key: round(counts[key] / n, 6) if n else None
                    for key in ("nearest_top1", "network_top1", "combined_top1",
                                "nearest_rr", "network_rr", "combined_rr")})


def evaluate_family_holdouts(projects, families, development, runs):
    """Fit each fold from scratch. No held-out windows participate in augmentation."""
    names = sorted({families[path] for path in projects})
    if len(names) < 2 or runs < 1:
        raise ValueError("Need at least two training families and one run")
    results = {}
    for family in names:
        train, held_out = [], []
        for path, windows in projects.items():
            (held_out if families[path] == family else train).extend(windows)
        if not any(map(usable, held_out)):
            raise ValueError(f"No comparable terminal labels in {family}")
        examples, layouts = augmented_training_examples(train)
        scores = []
        for seed in range(1729, 1729 + runs):
            model = fit(examples, development, seed=seed)
            scores.append(dict(seed=seed, epoch=model["selected_epoch"], **evaluate(held_out, model)))
        results[family] = dict(**layouts, scores=scores)
    return results


def serialize(model):
    raw = json.dumps(model, allow_nan=False, separators=(",", ":"), sort_keys=True)
    digest = sha256(raw.encode()).hexdigest()
    decode_model(raw, digest)
    return ('"""Generated by dwg_audit.report.train_terminal_ranker. Numeric weights only."""\n'
            f'SHA256 = "{digest}"\nMODEL = {raw!r}\n')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for split in ("train", "validation", "test"):
        parser.add_argument("--" + split, required=split != "test", nargs="+", type=Path,
                            help="Project findings directories")
    parser.add_argument("--family-root", type=Path, help="Keep each child directory in just one split")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--output", type=Path, help="Train and write _terminal_weights.py")
    mode.add_argument("--evaluate-bundled", action="store_true", help="Evaluate frozen weights without refitting")
    mode.add_argument("--family-holdout-runs", type=int, metavar="N",
                      help="Hold out each training family in turn and fit N seeds, without writing weights")
    args = parser.parse_args()
    if args.family_holdout_runs is not None:
        if args.family_holdout_runs < 1 or not args.family_root or args.test:
            parser.error("Family holdouts require N >= 1 and --family-root. Reserve --test for final evaluation.")
        families = check_families([args.train, args.validation], args.family_root)
        projects = {}
        _, validation = read_splits([args.train, args.validation], training_projects=projects)
        development, _ = training_examples(validation)
        results = evaluate_family_holdouts(projects, families, development, args.family_holdout_runs)
        print(json.dumps(dict(family_holdouts=results), indent=2))
        return
    splits = [args.train, args.validation]
    if args.test:
        splits.append(args.test)
    if args.family_root:
        check_families(splits, args.family_root)
    train, validation, *held_out = read_splits(splits)
    examples, layouts = augmented_training_examples(train)
    development, _ = training_examples(validation)
    model = bundled_model() if args.evaluate_bundled else fit(examples, development)
    metrics = dict(train=evaluate(train, model), validation=evaluate(validation, model))
    if held_out:
        test, = held_out
        metrics["test"] = evaluate(test, model)
        known = {_signature(g, 2) for g in train + validation + examples if usable(g)}
        unseen = [g for g in test if usable(g) and _signature(g, 2) not in known]
        metrics["unseen_test_windows"] = evaluate(unseen, model)
        metrics["dense_test_windows"] = evaluate([g for g in test if len(g.labels) >= 3], model)
        metrics["multi_lead_test_windows"] = evaluate([g for g in test if g.extra_wires], model)
    print(json.dumps(dict(metrics=metrics, version=model["version"], epoch=model["selected_epoch"],
                          **layouts), indent=2))
    if args.output:
        args.output.write_text(serialize(model), encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
