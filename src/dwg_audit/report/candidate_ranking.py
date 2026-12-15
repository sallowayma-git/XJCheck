"""Export endpoint ranking labels from reviewed connection proposals and fit offline.

The candidate snapshot must come from one findings run. Its groups contain a
physical port identity, a review family and the complete eligible candidate
list. Each candidate carries its proposal ID, one exact ledger evidence
reference and a feature vector normalised to [-1, 1].
"""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import random
from typing import Any

from dwg_audit.candidate_ranker import WEIGHT_SCHEMA, load_weights, rank_candidates


CANDIDATE_SCHEMA = "endpoint-ranking-candidates-v1"
SAMPLE_SCHEMA = "endpoint-ranking-samples-v1"
# On-disk contract of consume_electrical_connection_review_pack.
LEDGER_SCHEMA = "electrical-connection-consumption-v1"
EXPORT_SPLITS = {"training_candidate", "validation"}


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _feature_names(document: dict[str, Any]) -> tuple[str, ...]:
    names = document.get("feature_names")
    if not isinstance(names, list) or not names or not all(map(_text, names)):
        raise ValueError("feature_names must contain nonempty strings")
    if len(set(names)) != len(names):
        raise ValueError("feature_names must be unique")
    return tuple(names)


def _features(vector: Any, count: int) -> bool:
    return (
        isinstance(vector, list)
        and len(vector) == count
        and all(type(value) in (int, float) and -1 <= value <= 1 for value in vector)
    )


def _reviewed(row: dict[str, Any]) -> bool:
    if not _text(row.get("reviewer")) or not _text(row.get("reviewed_at")):
        return False
    try:
        return datetime.fromisoformat(row["reviewed_at"]).utcoffset() is not None
    except ValueError:
        return False


def candidate_endpoint_key(project: str, endpoint: dict[str, Any]) -> tuple[str, ...]:
    """Build an endpoint key from a P0 physical port or a P1 discovery row."""
    identity = (
        project,
        endpoint["file_id"],
        endpoint["sheet_id"],
        endpoint["instance_path"],
        endpoint["marker_handle"],
    )
    if not all(map(_text, identity)) or endpoint.get("project_id", project) != project:
        raise ValueError("invalid physical endpoint identity")
    return identity


def export_samples(
    candidate_snapshot: dict[str, Any],
    ledger: dict[str, Any],
    consumption_summary: dict[str, Any],
) -> dict[str, Any]:
    """Join evidence-bound candidates to explicit, binary human decisions."""
    project = candidate_snapshot.get("project_id")
    split = candidate_snapshot.get("split")
    if candidate_snapshot.get("schema_version") != CANDIDATE_SCHEMA or not _text(project):
        raise ValueError("invalid endpoint ranking candidate snapshot")
    if split not in EXPORT_SPLITS:
        raise ValueError("ranking samples require the training_candidate or validation split")
    for review_document in (ledger, consumption_summary):
        if (
            review_document.get("schema_version") != LEDGER_SCHEMA
            or review_document.get("project_id") != project
            or review_document.get("split") != split
        ):
            raise ValueError("candidate snapshot and review pack project or split mismatch")
    decisions = ledger.get("decisions")
    if (
        consumption_summary.get("valid") is not True
        or not isinstance(decisions, list)
        or ledger.get("decision_count") != len(decisions)
        or consumption_summary.get("decision_count") != len(decisions)
    ):
        raise ValueError("electrical connection review ledger did not pass validation")
    by_proposal = {}
    for row in decisions:
        proposal = row.get("proposal_id") if isinstance(row, dict) else None
        if not _text(proposal) or proposal in by_proposal:
            raise ValueError("missing or duplicate proposal ID in review ledger")
        by_proposal[proposal] = row

    names = _feature_names(candidate_snapshot)
    groups = candidate_snapshot.get("groups")
    if not isinstance(groups, list):
        raise ValueError("candidate snapshot must supply a groups list")
    group_keys = set()
    # The same proposal can be presented to both ends of a connection. Two groups
    # may therefore reference it independently, while IDs within each group are unique.
    samples = []
    rejected: Counter[str] = Counter()
    for group in groups:
        identity = candidate_endpoint_key(project, group["endpoint"])
        family = group.get("family")
        if not _text(family):
            raise ValueError("candidate group must specify its review family")
        group_key = (*identity, family)
        if group_key in group_keys:
            raise ValueError("duplicate physical endpoint and review family")
        group_keys.add(group_key)

        if group.get("candidate_set_complete") is not True:
            rejected["incomplete_candidate_set"] += 1
            continue
        candidates = group.get("candidates")
        if not isinstance(candidates, list) or len(candidates) < 2:
            rejected["insufficient_candidates"] += 1
            continue
        labels = []
        seen_candidates = set()
        seen_proposals = set()
        reason = None
        for candidate in candidates:
            candidate_id = candidate.get("candidate_id")
            proposal = candidate.get("proposal_id")
            evidence = candidate.get("evidence_ref")
            if (
                not _text(candidate_id)
                or candidate_id in seen_candidates
                or not _text(proposal)
                or proposal in seen_proposals
                or candidate.get("eligible") is not True
                or not isinstance(evidence, dict)
                or not _text(evidence.get("artifact"))
                or not _features(candidate.get("features"), len(names))
            ):
                reason = "invalid_candidate"
                break
            seen_candidates.add(candidate_id)
            seen_proposals.add(proposal)
            row = by_proposal.get(proposal)
            if row is None or not _reviewed(row):
                reason = "unreviewed_candidate"
                break
            if row.get("family") != family or evidence not in (row.get("evidence_refs") or []):
                reason = "candidate_evidence_mismatch"
                break
            decision = row.get("human_decision")
            if decision not in {"CONNECTED", "NOT_CONNECTED"}:
                reason = "indeterminate_review"
                break
            labels.append({
                "candidate_id": candidate_id,
                "proposal_id": proposal,
                "features": candidate["features"],
                "label": int(decision == "CONNECTED"),
            })
        if reason:
            rejected[reason] += 1
            continue
        selections = [row["candidate_id"] for row in labels if row["label"]]
        if len(selections) != 1:
            rejected["requires_one_selected_candidate"] += 1
            continue
        samples.append({
            "endpoint_key": list(identity),
            "family": family,
            "selected_candidate_id": selections[0],
            "candidates": labels,
        })

    return {
        "schema_version": SAMPLE_SCHEMA,
        "project_id": project,
        "split": split,
        "feature_names": list(names),
        "samples": samples,
        "rejected_groups_by_reason": dict(sorted(rejected.items())),
    }


def fit_weights(datasets: list[dict[str, Any]], family: str) -> dict[str, Any]:
    """Train a plain linear scorer from reviewed comparisons in training projects."""
    if not datasets or not _text(family):
        raise ValueError("at least one sample dataset and a review family are required")
    names = _feature_names(datasets[0])
    differences = []
    seen_projects = set()
    for dataset in datasets:
        project = dataset.get("project_id")
        if dataset.get("schema_version") != SAMPLE_SCHEMA or dataset.get("split") != "training_candidate":
            raise ValueError("fitting requires exported training_candidate datasets")
        if not _text(project) or project in seen_projects:
            raise ValueError("a training project must be supplied exactly once")
        seen_projects.add(project)
        if _feature_names(dataset) != names:
            raise ValueError("training datasets must use the same ordered feature schema")
        for group in dataset["samples"]:
            if group["family"] != family:
                continue
            candidates = group["candidates"]
            if len(candidates) < 2 or not all(
                type(row["label"]) is int and row["label"] in (0, 1) and _features(row["features"], len(names))
                for row in candidates
            ):
                raise ValueError("invalid training candidates")
            preferred = [row for row in candidates if row["label"] == 1]
            if len(preferred) != 1 or preferred[0]["candidate_id"] != group["selected_candidate_id"]:
                raise ValueError("invalid selected candidate in training samples")
            differences.extend(
                tuple(a - b for a, b in zip(preferred[0]["features"], row["features"], strict=True))
                for row in candidates
                if row["label"] == 0
            )
    if not differences:
        raise ValueError("no reviewed candidate comparisons for the requested family")

    weights = [0.0] * len(names)
    randomizer = random.Random(42164)
    for epoch in range(14):
        randomizer.shuffle(differences)
        learning_rate = 0.03 / (1 + epoch / 4)
        for difference in differences:
            margin = math.sumprod(weights, difference)
            decay = math.exp(-abs(margin))
            step = learning_rate * (decay if margin >= 0 else 1.0) / (1 + decay)
            for index, feature in enumerate(difference):
                weights[index] += step * feature
    return {
        "schema_version": WEIGHT_SCHEMA,
        "family": family,
        "feature_names": list(names),
        "weights": [round(weight, 8) for weight in weights],
        "comparison_count": len(differences),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export", help="Join a candidate snapshot to a consumed review pack")
    export.add_argument("snapshot", type=Path)
    export.add_argument("review_dir", type=Path)
    fit = commands.add_parser("fit", help="Fit weights for one candidate review family")
    fit.add_argument("family")
    fit.add_argument("samples", type=Path, nargs="+")
    rank = commands.add_parser("rank", help="Rank eligible candidates offline for one review family")
    rank.add_argument("family")
    rank.add_argument("weights", type=Path)
    rank.add_argument("snapshot", type=Path)
    for command in (export, fit, rank):
        command.add_argument("--output", type=Path, help="Write UTF-8 JSON to a new file")
    args = parser.parse_args()

    def read_document(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text(encoding="utf-8"))

    try:
        if args.command == "export":
            result = export_samples(
                read_document(args.snapshot),
                read_document(args.review_dir / "human_decision_ledger.json"),
                read_document(args.review_dir / "consumption_summary.json"),
            )
        elif args.command == "fit":
            result = fit_weights([read_document(path) for path in args.samples], args.family)
        else:
            snapshot = read_document(args.snapshot)
            if snapshot.get("schema_version") != CANDIDATE_SCHEMA:
                raise ValueError("invalid endpoint ranking candidate snapshot")
            names = _feature_names(snapshot)
            weights = load_weights(args.weights, args.family, names)
            result = []
            for group in snapshot["groups"]:
                if group["family"] != args.family:
                    continue
                candidate_endpoint_key(snapshot.get("project_id"), group["endpoint"])
                candidates = [candidate for candidate in group["candidates"] if candidate.get("eligible") is True]
                if not all(_features(candidate.get("features"), len(names)) for candidate in candidates):
                    raise ValueError("invalid candidate features")
                order = rank_candidates(weights, tuple(tuple(candidate["features"]) for candidate in candidates))
                result.append({
                    "endpoint": group["endpoint"],
                    "ranked_candidate_ids": [candidates[index]["candidate_id"] for index in order],
                })
        output = json.dumps(result, ensure_ascii=True, separators=(",", ":"))
        if args.output:
            with args.output.open("x", encoding="utf-8") as file:
                file.write(output + "\n")
        else:
            print(output)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
