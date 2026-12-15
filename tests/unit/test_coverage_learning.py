import json
import math

import pytest

from dwg_audit.domain.coverage_learning import build_learning_export, learning_hints, review_outcome


def _port(name="A", **kwargs):
    return {
        "kind": "port", "item_id": name, "project_id": "P", "project_key": "root",
        "file_id": "F", "sheet_id": "S", "instance_path": f"symbol[{name}]",
        "marker_handle": "discovered:left", "coordinates": [[1, 2]], "coverage_status": "candidate",
        "wire_contacts": [{"wire_handle": "H"}],
        "evidence": {"source": {"structure_id": "body"}, "peer_observations": [{"instance_path": "B"}]},
        **kwargs,
    }


def _wire(**kwargs):
    return {
        "kind": "wire", "project_id": "P", "file_id": "F", "sheet_id": "S",
        "item_id": "W", "handle": "H", "coordinates": [[1, 2], [1, 5]], "port_ids": ["A"],
        **kwargs,
    }


def _event(item, action="confirm", **kwargs):
    return {
        "event_id": f"{item['item_id']}-{action}", "run_id": "run", "evidence_hash": "hash",
        "project_id": item["project_id"], "project_key": item.get("project_key", "root"),
        "action": action, "item_id": item["item_id"], "item": item, **kwargs,
    }


def test_hints_match_structure_and_slot_across_instances_only_and_respect_undo():
    positive = _event(_port())
    negative = _event(_port("B"), "reject")
    target = _port("C")
    events = [positive, negative]
    hints = learning_hints(target, events)
    assert [row["item_id"] for row in hints] == ["A", "B"]
    assert all(row["conflict"] and row["coordinates"] == [[1, 2]] for row in hints)
    assert build_learning_export(events)["counts"]["conflicts"] == 1
    for other in (
        _port(), _port("C", instance_path="symbol[A]"), _port("C", marker_handle="discovered:right"),
        _port("C", project_key="another-root"), _port("C", evidence=[]),
        _port("C", evidence={"source": {"structure_id": "different"}}),
    ):
        assert learning_hints(other, [positive]) == []
    events.append(_event(_port("B"), "undo"))
    [hint] = learning_hints(target, events)
    assert not hint["conflict"] and hint["event_id"] == positive["event_id"]
    events.append(_event(_port(), "uncertain"))
    assert learning_hints(target, events) == []
    assert build_learning_export(events)["samples"] == []


def test_registered_source_requires_definition_and_port_id():
    def registered(name, slot):
        source = {"definition_fingerprint": "fingerprint", "registered_port_id": slot}
        return _port(name, evidence={"source": source})

    events = [_event(registered("A", "1"))]
    assert learning_hints(registered("B", "1"), events)
    assert not learning_hints(registered("B", "2"), events)
    assert not learning_hints(registered("B", None), events)


@pytest.mark.parametrize("action", ["duplicate", "uncertain", "undo", "correct"])
def test_no_implicit_negatives_even_with_other_options(action):
    event = _event(_port(), action, alternatives=[_wire(), _wire(item_id="W2")], note="review later")
    assert not review_outcome(event)["sample"]
    report = build_learning_export([event])
    assert report["knowledge"] == report["samples"] == report["ranking_groups"] == []


def test_explicit_contact_and_object_labels_are_independent():
    event = _event(_port(), contact="rejected", alternatives=[_wire()])
    samples = build_learning_export([event])["samples"]
    assert [(row["task"], row["label"]) for row in samples] == [("is_port", 1), ("port_wire_contact", 0)]
    assert samples[1]["features"]["endpoint_distance"] == 0.0
    assert samples[1]["wire_id"] == "W"
    for change in (
        {"contact": "uncertain"}, {"alternatives": [_wire(handle="wrong")]},
        {"alternatives": [_wire(sheet_id="S2")]}, {"item": _port(wire_contacts=[{}, {}])},
        {"alternatives": [_wire(), _wire(item_id="W2")]},
    ):
        [only] = build_learning_export([{**event, **change}])["samples"]
        assert only["task"] == "is_port"


def test_correct_requires_exact_target_and_explicit_label_never_rejects_neighbours():
    target = _wire(item_id="other", handle="H2", coordinates=[[9, 2], [10, 2]])
    event = _event(_port(), "correct", alternative=target, alternative_id="other",
                   alternatives=[target, _wire()], alternatives_complete=False)
    assert not review_outcome(event)["sample"]
    event["contact"] = "confirmed"
    report = build_learning_export([event])
    [sample] = report["samples"]
    assert sample["label"] == 1 and sample["wire_id"] == "other"
    assert sample["features"]["endpoint_distance"] == 8
    assert not report["ranking_groups"] and not report["knowledge"]
    assert not review_outcome({**event, "alternative_id": "wrong"})["sample"]


def test_same_pair_reviewed_from_both_ends_deduplicated_or_quarantined():
    left = _event(_port(), contact="confirmed", alternatives=[_wire()])
    right = _event(_wire(), "correct", contact="confirmed", alternative=_port(), alternative_id="A")
    report = build_learning_export([left, right])
    assert len(report["samples"]) == 2
    assert report["samples"][1]["event_ids"] == ["A-confirm", "W-correct"]
    right["contact"] = "rejected"
    report = build_learning_export([left, right])
    assert report["counts"]["conflicts"] == 1
    assert not review_outcome(right, [left, right])["sample"]
    assert [row["task"] for row in report["samples"]] == ["is_port"]
    assert build_learning_export([left, right, _event(_wire(), "undo")])["counts"]["samples"] == 2


def test_rejected_wire_conflicts_with_positive_contact_and_does_not_change_object_features():
    port = _event(_port(), contact="confirmed", alternatives=[_wire()])
    report = build_learning_export([port, _event(_wire(), "reject")])
    assert report["counts"]["conflicts"] == 1
    assert [(s["task"], s["label"]) for s in report["samples"]] == [("is_port", 1), ("is_wire", 0)]
    features = report["samples"][0]["features"]
    assert features["observed_wire_length"] == 3
    flipped = _event(_port(), "reject", alternatives=[_wire()])
    assert build_learning_export([flipped])["samples"][0]["features"] == features


def test_definition_space_geometry_ignores_world_location_and_drawing_scale():
    events = []
    for scale in (1, 10):
        port = _port(str(scale), coordinates=[[scale, -scale]], evidence={
            "slot_local": [[6 * scale, 2 * scale], [4 * scale, 2 * scale]],
            "body_size": [6 * scale, 4 * scale], "body_segment_count": 5,
        })
        events.append(_event(port))
    first, second = build_learning_export(events)["samples"]
    assert first["features"] == pytest.approx(second["features"])
    assert first["features"]["slot_y_fraction"] == 0.5
    assert first["features"]["lead_dx_fraction"] > 0


def test_binary_export_is_consumable_with_project_holdout_and_no_decision_features():
    # Tiny synthetic fixture only. Fit a nearest-centroid classifier on one
    # project and evaluate another without IDs, outcomes or review-derived inputs.
    events = []
    for project in ("train", "holdout"):
        events.append(_event(_port(project_id=project, project_key=project), note="unstructured review"))
        events.append(_event(_port("B", project_id=project, project_key=project, wire_contacts=[]), "reject"))
    rows = json.loads(json.dumps(build_learning_export(events), allow_nan=False))["samples"]
    assert all(row["evidence_hash"] and row["event_id"] and row["task"] == "is_port" for row in rows)
    names = sorted(rows[0]["features"])

    def vector(row):
        return [row["features"][name] for name in names]

    centroids = {row["label"]: vector(row) for row in rows if row["group_key"] == "train"}
    assert set(centroids) == {0, 1}
    holdout = [row for row in rows if row["group_key"] == "holdout"]
    assert len(holdout) == 2
    for row in holdout:
        prediction = min(centroids, key=lambda label: math.dist(centroids[label], vector(row)))
        assert prediction == row["label"]
    flipped = _event(_port("C", coverage_status="project_relation"), "reject", note="different")
    assert vector(build_learning_export([flipped])["samples"][0]) == centroids[1]
