from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import math
import sys
from types import SimpleNamespace as NS

import ezdxf
import numpy as np
import pytest

from dwg_audit import terminal_label_ranker as ranker
from dwg_audit.extract.text_geometry import cad_text_geometry
from dwg_audit.report import train_terminal_ranker as trainer


def _text(handle, value, x, y, **changes):
    attrs = dict(file_id="F", sheet_id="S", handle=handle, dxf_visible=True, entity_type="TEXT",
                 normalized_text=value, source_block_name=None, height=2., raw_height=2.,
                 text_geometry_json=json.dumps({"in_xy_plane": True, "corners": [[x - 1, y - 1], [x + 1, y - 1],
                                                              [x + 1, y + 1], [x - 1, y + 1]]}))
    return NS(**{**attrs, **changes})


def _port(side):
    x, value, handle = (0., "1QD7", "T1") if not side else (5., "1QD8", "T2")
    owner = "P" + str(side)
    return NS(file_id="F", sheet_id="S", marker_handle="shared_def", category="端子", record_id=owner,
              instance_path="/" + owner, insert_handle=owner, start_x=x - .5, end_x=x + .5, start_y=0., end_y=0.,
              endpoint_identity=value, wire_contacts=[dict(wire_handle="W", wire_side=side, x=x, y=0.)],
              label=dict(handle=handle, resolved=True, normalized=value), pin={}, reason_codes=[],
              validation=dict(definition_path="/" + owner, reciprocal_ok=True, stale_suspect=False, handle_resolved=True))


def _facts():
    line = NS(file_id="F", sheet_id="S", source_entity_type="LINE", source_block_name=None, dxf_visible=True,
              handle="W", start_x=0., start_y=0., end_x=5., end_y=0.)
    return [_port(0), _port(1)], [_text("T1", "1QD7", 0, 2), _text("T2", "1QD8", 5, 2)], [line]


def test_no_identity_information_or_reciprocal_ownership_in_network_input():
    ports, texts, lines = _facts()
    first, second = ranker.label_windows(ports, texts, lines)
    assert first.target != second.target
    ports[0].label, ports[1].label = ports[1].label, ports[0].label
    ports[0].endpoint_identity, ports[1].endpoint_identity = ports[1].endpoint_identity, ports[0].endpoint_identity
    for i, port in enumerate(ports):
        port.record_id = "other" + str(i)
        port.endpoint_identity = port.label["normalized"] = "8TT" + str(i)
        for text in texts:
            if text.handle == port.label["handle"]:
                text.normalized_text = port.endpoint_identity
                text.handle = port.label["handle"] = "R" + str(i)
    changed, other = ranker.label_windows(ports, texts, lines)
    assert changed.target == second.target and other.target == first.target
    assert first.features == changed.features and second.features == other.features
    model = ranker.bundled_model()
    assert set(model["features"]) == set(ranker.FEATURES)
    assert ranker.rank_window(model, first)["agrees"] is True
    assert ranker.rank_window(model, changed)["agrees"] is False


@pytest.mark.parametrize("fault", ["stale", "nonreciprocal", "foreign", "nested", "duplicate",
                                   "overlap", "missing", "wire_hidden", "wire_gap", "wire_z", "modelspace",
                                   "far_owner", "multiple", "not_terminal", "fallback", "pin_nonreciprocal"])
def test_ambiguous_or_unverified_anchor_abstains(fault):
    ports, texts, lines = _facts()
    p = ports[0]
    if fault == "stale":
        p.validation["stale_suspect"] = True
    elif fault == "nonreciprocal":
        p.validation["reciprocal_ok"] = False
    elif fault == "foreign":
        p.validation["definition_path"] = "/another"
    elif fault == "nested":
        p.instance_path = p.validation["definition_path"] = "/parent/P0"
    elif fault == "duplicate":
        ports.append(deepcopy(p))
    elif fault == "overlap":
        rival = deepcopy(p)
        rival.record_id = "rival"
        ports.append(rival)
    elif fault == "missing":
        p.label["handle"] = None
    elif fault == "wire_hidden":
        lines[0].dxf_visible = False
    elif fault == "wire_gap":
        lines[0].start_x += .01
    elif fault == "modelspace":
        lines[0].source_block_name = "foreign"
    elif fault == "far_owner":
        p.endpoint_identity = "3QD5"
    elif fault == "multiple":
        p.wire_contacts *= 2
    elif fault == "not_terminal":
        p.category = "内部元件"
    elif fault in ("fallback", "pin_nonreciprocal"):
        p.category = "装置端子"
        p.label = dict(handle="D", normalized="1QD", resolved=True)
        p.pin = dict(handle="T1", normalized="7", resolved=True, reciprocal_ok=fault != "pin_nonreciprocal",
                     resolution_method="definition_text_nearest" if fault == "fallback" else "instance_term_text")
    nonplanar = {("F", "W")} if fault == "wire_z" else set()
    assert "P0" not in [w.port_id for w in ranker.label_windows(ports, texts, lines, nonplanar=nonplanar)]


@pytest.mark.parametrize("change", ["distant", "unknown", "invisible", "tiny", "foreign_page", "duplicate", "hidden_owner"])
def test_window_never_inserts_reference_or_invents_a_negative(change):
    ports, texts, lines = _facts()
    if change == "distant":
        texts[0] = _text("T1", "1QD7", 100, 0)
    elif change == "unknown":
        texts[0].dxf_visible = None
    elif change == "invisible":
        texts[0].dxf_visible = False
    elif change == "tiny":
        texts[0].raw_height = .00001
    elif change == "foreign_page":
        texts[0].sheet_id = "T"
    elif change == "duplicate":
        texts.append(deepcopy(texts[0]))
    else:
        texts[0].source_block_name = "symbol"
    first = next(ranker.label_windows(ports, texts, lines))
    assert first.target is None and not trainer.usable(first)
    assert first.outside_reference == (("T1", "1QD7", 100.) if change == "distant" else None)
    assert not ranker.rank_window(ranker.bundled_model(), first)


def test_tie_single_and_crowded_have_no_ranked_suggestion():
    model = ranker.bundled_model()
    first, _ = ranker.label_windows(*_facts())
    for n in (1, 2, ranker.MAX_WINDOW + 1):
        changed = replace(first, labels=(first.labels[0],) * n, features=(first.features[0],) * n, target=0)
        assert ranker.rank_window(model, changed) is None


def test_equal_scoring_alternatives_can_be_inspected_without_a_chosen_number():
    ports, texts, lines = _facts()
    texts[1] = _text("T2", "1QD8", 0, 2)
    artifacts = NS(texts=texts, lines=lines, superworks=NS(ports=ports))
    model = ranker.bundled_model()
    for order in (texts, list(reversed(texts))):
        artifacts.texts = order
        window = next(ranker.label_windows(ports, order, lines))
        assert ranker.rank_window(model, window) is None
        item = dict(file_id="F", sheet_id="S", producer_ids=["P0"])
        summary = ranker.compare_terminal_labels(artifacts, NS(ports=[item]))
        assert summary["tied"] == 2 and summary["tied_items"] == 1
        assert summary["ranked"] == summary["review_items"] == summary["different"] == 0
        hint = item["label_ranking"]
        assert hint["status"] == "tied" and hint["native_handle"] == "T1"
        assert hint["candidates"] == [{"value": "1QD7", "handle": "T1"}, {"value": "1QD8", "handle": "T2"}]
        assert not {"top", "top_handle", "agrees", "native_rank"} & hint.keys()
        assert not hint["audit_eligible"] and not hint["training_eligible"]


@pytest.mark.parametrize("reason", ["missing_label", "shared_label", "unverified_reference"])
def test_missing_reference_diagnosis_requires_its_own_verified_physical_contact(reason):
    p, texts, lines, refs = _display_only()
    if reason == "missing_label":
        p.label = {}
    elif reason == "shared_label":
        refs["shared_label"] = True
    else:
        refs.pop("exclusive_label_handle")
    sw = NS(ports=[p], native_symbol_refs={("F", "S", "P0"): refs})
    artifacts = NS(texts=texts, lines=lines, superworks=sw)
    own = dict(file_id="F", sheet_id="S", producer_ids=["P0"])
    unrelated = [dict(own, sheet_id="other"), dict(own, producer_ids=["P0", "other"])]
    original = deepcopy(artifacts)
    summary = ranker.compare_terminal_labels(artifacts, NS(ports=[own, *unrelated]))
    assert summary["no_reference"] == summary["no_reference_items"] == 1
    assert summary["anchors"] == summary["review_items"] == summary["ranked"] == 0
    assert own.pop("label_ranking") == dict(status="no_reference", subject="terminal", reason=reason,
                                            audit_eligible=False, training_eligible=False)
    assert all("label_ranking" not in item for item in unrelated) and artifacts == original
    lines[0].start_x += .1
    assert not ranker.compare_terminal_labels(artifacts, NS(ports=[own]))["no_reference_items"]
    assert "label_ranking" not in own


def test_matching_the_other_wire_end_is_diagnostic_and_survives_order_reversal():
    ports, texts, lines = _facts()
    texts[0], texts[1] = _text("T1", "1QD7", 5, 2), _text("T2", "1QD8", 0, 2)
    artifacts = NS(texts=texts, lines=lines, superworks=NS(ports=ports), pairs=[dict(untouched=True)])
    coverage = NS(ports=[dict(file_id="F", sheet_id="S", producer_ids=["P0"], coverage_status="candidate"),
                          dict(file_id="F", sheet_id="S", pin_binding=dict(peer=dict(port_id="P0", identity="1QD7"))),
                          dict(file_id="F", sheet_id="T", producer_ids=["P0"]),
                          dict(file_id="F", sheet_id="S", producer_ids=["P0", "P1"])])
    saved = deepcopy(artifacts)
    original = deepcopy(coverage)
    result = ranker.compare_terminal_labels(artifacts, coverage)
    assert result["ranked"] == result["different"] == 2
    assert result["audit_eligible"] is False and artifacts == saved
    own, peer = [item.pop("label_ranking") for item in coverage.ports[:2]]
    assert own["opposite_owner"] == "/P1" and own["subject"] == "terminal"
    assert peer["subject"] == "peer" and not peer["agrees"] and not peer["audit_eligible"]
    assert peer["top"] == "1QD8" and peer["native"] == "1QD7" and not peer["training_eligible"]
    assert coverage == original
    texts.reverse()
    ports.reverse()
    ranker.compare_terminal_labels(artifacts, coverage)
    assert coverage.ports[0]["label_ranking"] == own


@pytest.mark.parametrize("fault", ["schema", "features", "width", "weight", "empty", "supervision", "checksum"])
def test_invalid_model_fails_closed(fault):
    model = ranker.bundled_model()
    if fault in ("schema", "supervision"):
        model[fault] = "different"
    elif fault == "features":
        model["features"].reverse()
    elif fault == "width":
        model["hidden"][0].pop()
    elif fault == "weight":
        model["out"][0] = float("nan")
    elif fault == "empty":
        model.update(out=[], bias=[], hidden=[])
    raw = json.dumps(model)
    with pytest.raises(ValueError):
        ranker.decode_model(raw, "bad" if fault == "checksum" else sha256(raw.encode()).hexdigest())


def test_missing_model_does_not_change_any_coverage_item(monkeypatch):
    def unavailable():
        raise FileNotFoundError("no weights")
    monkeypatch.setattr(ranker, "bundled_model", unavailable)
    coverage = NS(ports=[{"coverage_status": "candidate", "electrical_union_eligible": False}])
    saved = deepcopy(coverage)
    assert ranker.compare_terminal_labels(NS(), coverage)["status"] == "unavailable"
    assert coverage == saved


def test_training_listwise_gradient_and_reproducibility():
    groups = list(ranker.label_windows(*_facts()))
    batch = trainer._batch(groups)
    model = trainer.fit(groups, groups, width=3, epochs=3)
    assert trainer.serialize(model) == trainer.serialize(trainer.fit(groups, groups, width=3, epochs=3))
    params = [np.array(model[k]) for k in ("hidden", "bias", "out")]
    _, gradients = trainer._loss(params, batch, gradient=True)
    for i, index in enumerate([(1, 2), 1, 1]):
        h = 1e-5
        params[i][index] += h
        forward = trainer._loss(params, batch)
        params[i][index] -= 2*h
        backward = trainer._loss(params, batch)
        params[i][index] += h
        assert gradients[i][index] == pytest.approx((forward - backward) / (2*h), abs=1e-7)


def test_training_rejects_reused_project_or_drawing(monkeypatch):
    groups = list(ranker.label_windows(*_facts()))
    for duplicate in (("same", {"other"}), ("other", {"same"})):
        inputs = [("same", {"same"}, groups), (*duplicate, groups)]
        monkeypatch.setattr(trainer, "windows_from_findings", lambda i: inputs[i])
        with pytest.raises(ValueError, match="Duplicate"):
            trainer.read_splits([[0], [1]])


def _branches():
    ports, texts, lines = _facts()
    second = deepcopy(lines[0])
    second.handle, second.end_x, second.end_y = "V", 0., 10.
    lines.append(second)
    ports[0].wire_contacts.append(dict(wire_handle="V", wire_side=0, x=0., y=0.))
    return ports, texts, lines


def test_branch_pooling_does_not_depend_on_order_or_multiply_the_training_target():
    ports, texts, lines = _branches()
    first, second = ranker.label_windows(ports, texts, lines)
    assert first.wires == (("V", 0), ("W", 0)) and second.wires == (("W", 1),)
    ports[0].wire_contacts.reverse()
    assert list(ranker.label_windows(ports, texts, reversed(lines))) == [first, second]
    summary = ranker.compare_terminal_labels(
        NS(superworks=NS(ports=ports), texts=texts, lines=lines),
        NS(ports=[dict(file_id="F", sheet_id="S", producer_ids=["P0"])]))
    assert summary["multi_lead"] == summary["multi_lead_items"] == 1
    assert summary["anchors"] == summary["physical_anchors"] == 2


@pytest.mark.parametrize("fault", ["hidden", "sibling", "cut", "collinear_copy", "z", "duplicate_handle",
                                   "partial_gap", "empty_lead", "duplicate_claim"])
def test_invalid_secondary_lead_does_not_fall_back_to_first(fault):
    ports, texts, lines = _branches()
    bad = lines[-1]
    if fault == "hidden":
        bad.dxf_visible = False
    elif fault == "sibling":
        bad.sheet_id = "T"
    elif fault == "cut":
        bad.start_x = .004
    elif fault == "collinear_copy":
        bad.end_x, bad.end_y = 10., 0.
    elif fault == "duplicate_handle":
        lines.append(deepcopy(bad))
    elif fault == "partial_gap":
        # Both endpoints are close to the marker, but not to each other.
        lines[0].start_x, bad.start_x = -.0009, .0009
    elif fault == "empty_lead":
        bad.end_y = 0.
    elif fault == "duplicate_claim":
        rival = deepcopy(ports[0])
        rival.wire_contacts = [rival.wire_contacts[1]]
        rival.record_id = "third"
        ports.append(rival)
    z = {("F", "V")} if fault == "z" else set()
    assert [g.port_id for g in ranker.label_windows(ports, texts, lines, nonplanar=z)] == ["P1"]


def test_unrelated_page_cannot_contribute_an_insert_or_become_a_competing_symbol():
    facts = _facts()
    expected = list(ranker.label_windows(*facts))
    other = deepcopy(facts)
    for rows in other:
        for row in rows:
            row.file_id = "G"
    other[0][1].start_x, other[0][1].end_x = .2, 1.2
    symbols = [NS(file_id="G", sheet_id="S", instance_path="/P1", insert_handle="P1",
                  insert_x=0., insert_y=2.)]
    groups = ranker.label_windows(*(a + b for a, b in zip(facts, other)), symbols=symbols)
    assert [g for g in groups if g.file_id == "F"] == expected


def test_features_follow_the_rotated_drawing_and_are_independent_of_insert_names():
    ports, texts, lines = _facts()
    original = list(ranker.label_windows(ports, texts, lines))

    def transform(x, y):
        return 100 - 2 * y, -15 + 2 * x

    for obj in ports + lines:
        obj.start_x, obj.start_y = transform(obj.start_x, obj.start_y)
        obj.end_x, obj.end_y = transform(obj.end_x, obj.end_y)
    for p in ports:
        p.insert_handle = "new" + p.insert_handle
        p.validation["definition_path"] = p.instance_path = "/" + p.insert_handle
        for contact in p.wire_contacts:
            contact["x"], contact["y"] = transform(contact["x"], contact["y"])
    for text in texts:
        corners = json.loads(text.text_geometry_json)["corners"]
        text.text_geometry_json = json.dumps({"in_xy_plane": True, "corners": [transform(*p) for p in corners]})
        text.height *= 2
    rotated = list(ranker.label_windows(ports, texts, lines))
    assert len(rotated) == len(original)
    for left, right in zip(original, rotated):
        assert {l.handle: f for l, f in zip(left.labels, left.features)} == {
            l.handle: f for l, f in zip(right.labels, right.features)}


def _pin_only():
    ports, texts, lines = _facts()
    p = ports[0]
    p.category, p.port_number = "装置端子", "7"
    p.endpoint_identity, p.label = None, {}
    p.pin = dict(handle="T1", resolved=True, normalized="123", reciprocal_ok=True,
                 resolution_method="instance_term_text")
    p.reason_codes = ["missing_label_reference"]
    p.validation.update(reciprocal_ok=False, handle_resolved=False)
    texts[0].normalized_text = "123"
    meta = dict(visible=True, point_markers=[p.marker_handle], label_reference="zero",
                pin_texts={"7": deepcopy(p.pin)}, pin_references={"7": "reciprocal"})
    return p, texts, lines, meta


def test_local_pin_is_reviewable_without_device_and_is_not_a_training_target():
    p, texts, lines, meta = _pin_only()
    refs = {("F", "S", "P0"): meta}
    group, = ranker.label_windows([p], texts, lines, native_refs=refs)
    assert group.local_pin and ranker.comparable(group) and not trainer.usable(group)
    assert trainer.training_examples([group]) == ([], 0)
    item = dict(file_id="F", sheet_id="S", producer_ids=["P0"])
    totals = ranker.compare_terminal_labels(
        NS(texts=texts[:1], lines=lines, superworks=NS(ports=[p], native_symbol_refs=refs)), NS(ports=[item]))
    assert totals["single"] == totals["local_items"] == 1 and totals["ranked"] == 0
    assert item["label_ranking"]["status"] == "single_reference"
    assert item["label_ranking"]["native"] == "123" and p.endpoint_identity is None
    assert not item["label_ranking"]["training_eligible"] and not item["label_ranking"]["audit_eligible"]


@pytest.mark.parametrize("fault", ["hidden", "other_owner", "not_zero", "wrong_marker", "wrong_slot",
                                   "nonreciprocal", "other_text", "adopted", "stale"])
def test_local_pin_requires_direct_instance_and_slot_evidence(fault):
    p, texts, lines, meta = _pin_only()
    if fault == "hidden":
        meta["visible"] = False
    elif fault == "not_zero":
        meta["label_reference"] = "absent"
    elif fault == "wrong_marker":
        meta["point_markers"] = ["foreign"]
    elif fault == "wrong_slot":
        p.port_number = "8"
    elif fault == "nonreciprocal":
        meta["pin_texts"]["7"]["reciprocal_ok"] = False
    elif fault == "other_text":
        meta["pin_texts"]["7"]["handle"] = "T2"
    elif fault == "adopted":
        meta["pin_references"]["7"] = "zero"
    elif fault == "stale":
        p.reason_codes.append("stale_label_reference")
    refs = {("F", "S", "other" if fault == "other_owner" else "P0"): meta}
    assert list(ranker.label_windows([p], texts, lines, native_refs=refs)) == []


def test_single_shared_display_is_not_an_independent_slot_label():
    p, texts, lines, meta = _pin_only()
    p.endpoint_identity, p.label = "A123", dict(normalized="A", handle="D", resolved=True)
    p.validation.update(reciprocal_ok=True, handle_resolved=True)
    p.port_number, p.reason_codes = "8", []
    meta["label_reference"] = "reciprocal"
    meta["pin_references"]["8"] = "zero"
    refs = {("F", "S", "P0"): meta}
    group, = ranker.label_windows([p], texts, lines, native_refs=refs)
    assert group.shared_display and not group.local_pin and not trainer.usable(group)
    meta["pin_texts"]["9"] = {**p.pin, "handle": "T2"}
    assert not list(ranker.label_windows([p], texts, lines, native_refs=refs))


def test_duplicate_candidate_handles_and_contradictory_layouts_cannot_supervise():
    a, b = ranker.label_windows(*_facts())
    duplicate = replace(a, labels=(*a.labels, a.labels[1]), features=(*a.features, a.features[0]))
    assert not trainer.usable(duplicate)
    assert ranker.rank_window(ranker.bundled_model(), duplicate) is None
    reversed_a = replace(a, target=1 - a.target, labels=a.labels[::-1], features=a.features[::-1])
    assert trainer.training_examples([a, reversed_a, a]) == ([a], 0)
    assert trainer.training_examples([a, replace(a, target=1 - a.target), b]) == ([b], 1)


def test_centered_training_variant_matches_a_real_reanchoring_and_leaves_the_original_untouched():
    ports, texts, lines = _two_contacts()
    for text in texts:
        text.entity_type = "MTEXT"
        text.text_geometry_json = json.dumps({**json.loads(text.text_geometry_json), "attachment_point": 6})
    group = next(ranker.label_windows(ports, texts, lines))
    original = deepcopy(group)
    samples, counts = trainer.augmented_training_examples([group, group, replace(group, local_pin=True)])
    assert counts == dict(train_layouts=1, centered_variants=1, excluded_layouts=0, excluded_variants=0)
    assert samples[0] == group == original
    for text in texts:
        text.text_geometry_json = json.dumps({**json.loads(text.text_geometry_json), "attachment_point": 5})
    centered = next(ranker.label_windows(ports, texts, lines))
    assert samples[1] == centered and centered.target == group.target
    assert centered.features != group.features and centered.other_views != group.other_views
    assert trainer.augmented_training_examples([centered, group])[0] == [centered, group]


def test_augmentation_cannot_revive_quarantined_layouts_or_create_an_answer_from_a_partial_label():
    ports, texts, lines = _facts()
    centered = next(ranker.label_windows(ports, texts, lines))
    for text in texts:
        text.entity_type = "MTEXT"
        text.text_geometry_json = json.dumps({**json.loads(text.text_geometry_json), "attachment_point": 4})
    original = next(ranker.label_windows(ports, texts, lines))
    groups = [original, centered, replace(centered, target=1 - centered.target)]
    examples, info = trainer.augmented_training_examples(groups)
    assert examples == [original] and info["excluded_layouts"] == 1 and not info["centered_variants"]
    assert not trainer.augmented_training_examples([replace(original, **{k: True}) for k in (
        "shared_display", "local_pin", "symbol_display")])[0]


def test_training_separates_design_series_even_when_file_hashes_differ(tmp_path):
    batches = []
    for i, family in enumerate(("family1", "family2", "family1")):
        d = tmp_path / f"project{i}"
        d.mkdir()
        (d / "findings.json").write_text(json.dumps({"input_root": str(tmp_path / family / str(i))}))
        batches.append([d])
    trainer.check_families(batches[:2], tmp_path)
    with pytest.raises(ValueError, match="family"):
        trainer.check_families(batches, tmp_path)


def test_family_holdouts_split_before_augmentation_and_never_write_fold_models(tmp_path, monkeypatch, capsys):
    a, b = ranker.label_windows(*_facts())
    projects = []
    for i, family in enumerate(("alpha", "beta", "alpha", "dev")):
        folder = tmp_path / str(i)
        folder.mkdir()
        (folder / "findings.json").write_text(json.dumps({"input_root": str(tmp_path / family / str(i))}))
        projects.append(folder)
    def load(path):
        sample = a if path.name in ("0", "2") else b
        return path.name, {path.name}, [replace(sample, file_id=path.name)]
    monkeypatch.setattr(trainer, "windows_from_findings", load)
    calls = []
    def fit(examples, development, *, seed):
        calls.append(({g.file_id for g in examples}, {g.file_id for g in development}, seed))
        return ranker.bundled_model()
    monkeypatch.setattr(trainer, "fit", fit)
    monkeypatch.setattr(sys, "argv", ["ranker", "--family-root", str(tmp_path), "--train", *map(str, projects[:3]),
                                    "--validation", str(projects[3]), "--family-holdout-runs", "2"])
    trainer.main()
    scores = json.loads(capsys.readouterr().out)["family_holdouts"]
    assert [r["groups"] for r in scores["alpha"]["scores"]] == [2, 2]
    assert [r["groups"] for r in scores["beta"]["scores"]] == [1, 1]
    assert calls == [(ids, {"3"}, seed) for ids in ({"1"}, {"0"}) for seed in (1729, 1730)]
    assert set(tmp_path.iterdir()) == set(projects)
    with pytest.raises(ValueError, match="two training families"):
        trainer.evaluate_family_holdouts({"one": [a]}, {"one": "alpha"}, [b], 1)


@pytest.mark.parametrize("extra", [[], ["--family-root", "root", "--test", "reserved"],
                                   ["--family-root", "root", "--output", "weights.py"]])
def test_family_holdout_mode_rejects_mixed_evaluation_and_export(extra, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["ranker", "--train", "a", "--validation", "b",
                                    "--family-holdout-runs", "1", *extra])
    with pytest.raises(SystemExit) as error:
        trainer.main()
    assert error.value.code == 2


@pytest.mark.parametrize("attachment", range(1, 10))
@pytest.mark.parametrize("angle", [0, 90, 33])
def test_attachment_uses_rotated_layout_not_a_horizontal_box(attachment, angle):
    ent = ezdxf.new().modelspace().add_mtext("T01~12", dxfattribs={
        "insert": (17., 24.), "attachment_point": attachment, "char_height": 2., "rotation": angle})
    label = ranker._label(_text("A", "T01~12", 0., 0., entity_type="MTEXT",
                                text_geometry_json=json.dumps(cad_text_geometry(ent))))
    assert label.attachment == pytest.approx((17., 24.))


@pytest.mark.parametrize("kind", ["TEXT", "MTEXT"])
@pytest.mark.parametrize("mode", ["height", "tilt", "unknown"])
def test_off_plane_or_unverified_text_is_neither_reference_nor_training_negative(kind, mode):
    ports, texts, lines = _facts()
    m = ezdxf.new().modelspace()
    attrs = {"insert": (0., 2., 1. if mode == "height" else 0.)}
    if mode == "tilt":
        attrs["extrusion"] = (0., .6, .8)
    ent = (m.add_mtext if kind == "MTEXT" else m.add_text)("1QD7", dxfattribs=attrs)
    geometry = cad_text_geometry(ent)
    if mode == "unknown":
        del geometry["in_xy_plane"]
    texts[0].text_geometry_json = json.dumps(geometry)
    texts[0].entity_type = kind
    first, second = ranker.label_windows(ports, texts, lines)
    assert first.target is None and second.target == 0
    assert [l.handle for l in second.labels] == ["T2"]
    assert not trainer.usable(first) and not trainer.usable(second)


def _display_only():
    ports, texts, lines = _facts()
    p = ports[0]
    p.category, p.port_number = "装置端子", "1"
    p.endpoint_identity = None
    p.reason_codes = ["unresolved_pin_text", "nonreciprocal_pin"]
    refs = dict(visible=True, point_markers=[p.marker_handle], label_reference="reciprocal",
                exclusive_label_handle="T1", pin_texts={}, pin_references={"1": "zero", "2": "zero"})
    return p, texts, lines, refs


@pytest.mark.parametrize("mode", ["ranked", "single_reference", "symbol_reference"])
def test_exclusive_display_is_not_a_pin_identity_or_a_training_target(mode):
    p, texts, lines, refs = _display_only()
    if mode == "single_reference":
        texts.pop()
    elif mode == "symbol_reference":
        lines[0].start_x = p.wire_contacts[0]["x"] = .012
    sw = NS(ports=[p], native_symbol_refs={("F", "S", "P0"): refs})
    source = NS(texts=texts, lines=lines, superworks=sw)
    original = deepcopy(source)
    windows = list(ranker.label_windows([p], texts, lines, native_refs=sw.native_symbol_refs))
    assert len(windows) == int(mode != "symbol_reference")
    assert all(g.symbol_display and not g.local_pin and not trainer.usable(g) for g in windows)
    observation = dict(file_id="F", sheet_id="S", producer_ids=["P0"])
    summary = ranker.compare_terminal_labels(source, NS(ports=[observation]))
    result = observation["label_ranking"]
    assert summary["display_instances"] == summary["symbol_items"] == 1
    assert summary["unranked_symbol_items"] == int(mode == "symbol_reference")
    assert summary["ranked"] == int(mode == "ranked")
    assert summary["anchored_displays"] == summary["physical_anchors"] == len(windows)
    assert result["symbol_display"] and result["pin_slots"] == "zero"
    assert result["native"] == "1QD7" and result["status"] == mode
    assert not result["audit_eligible"] and not result["training_eligible"]
    assert source == original and p.endpoint_identity is None
    if mode == "symbol_reference":
        assert not {"model", "top", "agrees", "native_rank"} & result.keys()


@pytest.mark.parametrize("kind", ["missing_fields", "terminal_range"])
def test_no_slot_fields_and_blank_terminal_slots_have_distinct_provenance(kind):
    p, texts, lines, refs = _display_only()
    if kind == "missing_fields":
        p.reason_codes = ["unresolved_pin_text"]
        refs["pin_references"] = {}
    else:
        p.category = "端子"
        p.reason_codes = ["nonreciprocal_pin"]
        p.pin = dict(handle="", resolved=False, reciprocal_ok=False)
        p.endpoint_identity = texts[0].normalized_text = p.label["normalized"] = "TD5~6"
    native = {("F", "S", "P0"): refs}
    group, = ranker.label_windows([p], texts, lines, native_refs=native)
    assert group.symbol_display and not group.local_pin and not trainer.usable(group)
    assert not group.other_views
    info = dict(file_id="F", sheet_id="S", producer_ids=["P0"])
    ranker.compare_terminal_labels(
        NS(texts=texts, lines=lines, superworks=NS(ports=[p], native_symbol_refs=native)), NS(ports=[info]))
    assert info["label_ranking"]["pin_slots"] == ("absent" if kind == "missing_fields" else "zero")
    assert info["label_ranking"]["native"] == texts[0].normalized_text
    assert p.endpoint_identity == (None if kind == "missing_fields" else "TD5~6")
    # Neither an absent evidence envelope nor one populated neighbouring
    # slot permits a whole-symbol fallback.
    del refs["pin_references"]
    assert not list(ranker.label_windows([p], texts, lines, native_refs=native))
    refs["pin_references"] = {"2": "reciprocal"}
    assert not list(ranker.label_windows([p], texts, lines, native_refs=native))


@pytest.mark.parametrize("fault", ["shared", "wrong_owner", "other_slot", "absent", "duplicate_claim",
                                   "stale", "no_reverse", "unknown_slot", "hidden"])
def test_symbol_display_cannot_borrow_a_prefix_or_discard_pin_evidence(fault):
    p, texts, lines, refs = _display_only()
    ports = [p]
    if fault == "shared":
        refs["shared_label"] = True
    elif fault == "wrong_owner":
        refs["exclusive_label_handle"] = "T2"
    elif fault == "other_slot":
        refs["pin_references"]["2"] = "reciprocal"
    elif fault == "absent":
        refs["pin_references"] = {}
    elif fault == "duplicate_claim":
        other = _port(1)
        other.label = deepcopy(p.label)
        ports.append(other)
    elif fault == "stale":
        p.reason_codes.append("stale_label_reference")
    elif fault == "no_reverse":
        refs.pop("exclusive_label_handle")
    elif fault == "unknown_slot":
        del refs["pin_references"]["1"]
    else:
        refs["visible"] = False
    for lines_arg in (lines, []):
        displays = {}
        assert not list(ranker.label_windows(ports, texts, lines_arg, native_refs={("F", "S", "P0"): refs},
                                             unranked_displays=displays))
        assert not displays


def _two_contacts():
    (one, two), texts, lines = _facts()
    two.insert_handle, two.instance_path = one.insert_handle, one.instance_path
    two.validation["definition_path"] = one.instance_path
    one.marker_handle, two.marker_handle = "M1", "M2"
    two.endpoint_identity, two.label = one.endpoint_identity, deepcopy(one.label)
    other = deepcopy(lines[0])
    lines[0].end_x = -10.
    other.handle, other.start_x = "V", 15.
    two.wire_contacts[0]["wire_handle"] = "V"
    return [one, two], texts, [*lines, other]


def test_same_display_averages_each_candidate_without_seeing_the_reference():
    ports, texts, lines = _two_contacts()
    left, right = ranker.label_windows(ports, texts, lines)
    model = ranker.bundled_model()
    assert left.other_views == (ranker.ContactView("M2", right.features),)
    assert right.other_views == (ranker.ContactView("M1", left.features),)
    raw_left, combined_left = ranker.view_scores(model, left)
    raw_right, combined_right = ranker.view_scores(model, right)
    assert combined_left == combined_right == [(a + b) / 2 for a, b in zip(raw_left, raw_right)]
    for p in ports:
        p.label.update(handle="T2", normalized="1QD8")
        p.endpoint_identity = "1QD8"
    changed, _ = ranker.label_windows(ports, texts, lines)
    assert changed.target != left.target and ranker.view_scores(model, changed) == (raw_left, combined_left)
    _, reverse = ranker.label_windows(ports[::-1], texts[::-1], lines[::-1])
    by_handle = lambda g: dict(zip((l.handle for l in g.labels), ranker.view_scores(model, g)[1]))
    assert by_handle(left) == by_handle(reverse)


@pytest.mark.parametrize("fault", ["same_name_other_insert", "other_candidates", "another_marker_copy",
                                    "slotted", "pin_text", "cut", "nonplanar"])
def test_only_distinct_contacts_of_an_unpartitioned_terminal_may_share_scores(fault):
    ports, texts, lines = _two_contacts()
    one, two = ports
    raw = dict(visible=True, label_reference="reciprocal", point_markers=["M1", "M2"])
    refs = {("F", "S", "P0"): raw}
    if fault == "same_name_other_insert":
        two.insert_handle = "P1"
        two.instance_path = two.validation["definition_path"] = "/P1"
        refs["F", "S", "P1"] = deepcopy(raw)
    elif fault == "other_candidates":
        texts.append(_text("X", "extra", -8., 0.))
    elif fault == "another_marker_copy":
        two.marker_handle = one.marker_handle
    elif fault == "slotted":
        raw["pin_references"] = {"1": "reciprocal", "2": "reciprocal"}
    elif fault == "pin_text":
        two.pin = {"handle": "independent"}
    elif fault == "cut":
        lines[1].end_x += .01
    nonplanar = {("F", "V")} if fault == "nonplanar" else set()
    windows = list(ranker.label_windows(ports, texts, lines, native_refs=refs, nonplanar=nonplanar))
    assert len(windows) == (1 if fault in ("cut", "nonplanar") else 2)
    assert all(not g.other_views for g in windows)


@pytest.mark.parametrize("angle", [0., math.pi / 2, .5421, 2.38])
def test_search_circle_survives_rotated_layout_roundoff_without_admitting_outside_text(angle):
    ports, texts, lines = _facts()
    c, s = math.cos(angle), math.sin(angle)
    def rotate(x, y):
        return -392.47 + c*x - s*y, 73.26 + s*x + c*y

    texts.append(_text("edge", "17", -9., 0.))
    texts.append(_text("outside", "18", -9.000001, 0.))
    for item in ports + lines:
        item.start_x, item.start_y = rotate(item.start_x, item.start_y)
        item.end_x, item.end_y = rotate(item.end_x, item.end_y)
    for port in ports:
        for contact in port.wire_contacts:
            contact["x"], contact["y"] = rotate(contact["x"], contact["y"])
    for text in texts:
        geometry = json.loads(text.text_geometry_json)
        geometry["corners"] = [rotate(*p) for p in geometry["corners"]]
        text.text_geometry_json = json.dumps(geometry)
    first = next(ranker.label_windows(ports, texts, lines))
    assert {label.handle for label in first.labels} == {"T1", "T2", "edge"}
