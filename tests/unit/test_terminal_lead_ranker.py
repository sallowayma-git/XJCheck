"""The direction expert sees terminal geometry, never the answer."""
import hashlib
import json
import math
from types import SimpleNamespace

import pytest

from dwg_audit import _lead_weights, terminal_lead_ranker as rank
from dwg_audit.report import train_lead_ranker as training


def _port(name, x, y, *, owner="M", sheet="S", file="F", transform=lambda x, y: (x, y)):
    a, b = transform(x - .5, y), transform(x + .5, y)
    return SimpleNamespace(file_id=file, sheet_id=sheet, record_id=name, category="端子",
        insert_handle=owner, instance_path="/" + owner, start_x=a[0], start_y=a[1], end_x=b[0], end_y=b[1],
        validation=dict(definition_path="/" + owner, handle_resolved=True, reciprocal_ok=True, stale_suspect=False),
        wire_contacts=[], reason_codes=[], endpoint_identity="QD1", port_number="1")


def _ports(fn):
    return [_port("facing", 10, 0, transform=fn), _port("far", 15, 0, transform=fn),
            _port("nearby", 5, 5, owner="other", transform=fn)]


def test_rotation_scale_mirror_direction_length_and_record_order_do_not_choose_the_target():
    model = rank.bundled_model()
    original = rank.LeadLayout(_ports(lambda x, y: (x, y))).field(("F", "S"), (0, 0), (5, 0))
    assert rank.compare_lead(model, original, "facing")["status"] == "agrees"
    for angle in (.45, 0, 1.5 * math.pi):
        c, s = math.cos(angle), math.sin(angle)

        def transform(x, y):
            return (100 + 7 * (x * c + y * s), -300 + 7 * (x * s - y * c))

        ports = _ports(transform)
        for p in ports:
            p.endpoint_identity = "unrelated"
            p.wire_contacts = [{"wire_handle": "x"}]
        current = rank.LeadLayout(reversed(ports)).field(("F", "S"), (100, -300), (c * 200, s * 200))
        for first, second in zip(original.features, reversed(current.features)):
            assert first == pytest.approx(second, abs=1e-10)
        assert rank.compare_lead(model, current, "facing")["status"] == "agrees"
        assert rank.compare_lead(model, current, "far")["status"] == "different"


def test_local_marker_geometry_excludes_other_sheets_and_nested_instances():
    nested = _port("nested", 10, 0)
    nested.instance_path = nested.validation["definition_path"] = "/N/M"
    layout = rank.LeadLayout([_port("p", 10, 0), _port("q", 10, 0, sheet="T"), nested,
                              _port("r", 10, 0, file="G")])
    field = layout.field(("F", "S"), (0, 0), (1, 0))
    assert field.ids == ("p",)
    assert rank.compare_lead(None, field, "p")["status"] == "single"
    assert rank.compare_lead(None, field, "q")["status"] == "outside_field"
    assert not layout.field(("F", "S"), (0, 0), (-1, 0))
    assert not layout.field(("F", "S"), (0, 0), (0, 0))


def test_order_ties_and_unavailable_model_do_not_supply_any_marker():
    field = rank.LeadLayout([_port("a", 10, 0), _port("b", 10, 0)]).field(("F", "S"), (0, 0), (1, 0))
    assert rank.compare_lead(None, field, "a")["status"] == "unavailable"
    for key in field.ids:
        check = rank.compare_lead(rank.bundled_model(), field, key)
        assert check["status"] == "uncertain" and "top_id" not in check
    assert training.unique_examples([training.Example(field, 0)])[0] == []
    assert not rank.LeadLayout([_port(str(i), 10, 0) for i in range(rank.MAX_MARKERS + 1)]).field(
        ("F", "S"), (0, 0), (1, 0))


def test_repeated_geometry_is_deduplicated_and_contradictory_labels_quarantined():
    f = rank.Field(("one", "two"), ((0.,), (1.,)))
    a, b = training.Example(f, 0), training.Example(f, 1)
    assert training.unique_examples([a, a]) == ([a], 0)
    assert training.unique_examples([a, b]) == ([], 1)
    model = rank.bundled_model()
    assert model["version"].startswith("TLP-1.") and model["supervision"] == "native_wire_end"
    assert model["features"] == list(rank.FEATURES)
    with pytest.raises(ValueError, match="checksum"):
        rank.decode_model(_lead_weights.MODEL + " ", _lead_weights.SHA256)
    bad = json.dumps(dict(model, features=["expected_id"]))
    with pytest.raises(ValueError):
        rank.decode_model(bad, hashlib.sha256(bad.encode()).hexdigest())


@pytest.mark.parametrize("fault", [None, "foreign_file", "number", "no_recipient", "nonplanar", "duplicate",
                                     "invalid_ref", "displaced", "contact_wrong_side", "hidden"])
def test_training_labels_require_a_matching_native_declaration_and_an_exact_contact(fault):
    ports = _ports(lambda x, y: (x, y))
    p = ports[0]
    p.wire_contacts = [dict(wire_handle="W", wire_side=int(fault != "contact_wrong_side"), x=10, y=0)]
    if fault == "invalid_ref":
        p.validation["reciprocal_ok"] = False
    line = SimpleNamespace(start_x=0, start_y=0, end_x=10 if fault != "displaced" else 10.02, end_y=0,
                           file_id="F", sheet_id="S", handle="W", source_entity_type="LINE",
                           dxf_visible=fault != "hidden", source_block_name=None, layer="CONNECT")
    end = dict(file_id="G" if fault == "foreign_file" else "F", category="端子", identity="QD1",
               status="resolved", identity_source="sw_port", port_ids=[] if fault == "no_recipient" else ["facing"],
               device="QD", seq="2" if fault == "number" else "1", terminal_handle="M", port_number="1")
    r = SimpleNamespace(source_kind="LOGGEN", source_handle="REC", file_id="F", sheet_id="S", end_count=1,
                        wire_handles_json='["W"]', ends_json=json.dumps([end]))
    groups = list(training.observations(ports, [line], [r, r] if fault == "duplicate" else [r],
                                       {("F", "W")} if fault == "nonplanar" else set()))
    assert len(groups) == int(fault is None)


def test_copied_source_in_another_split_is_not_a_holdout(monkeypatch, tmp_path):
    monkeypatch.setattr(training, "check_families", lambda *args: None)
    monkeypatch.setattr(training, "load", lambda path: (path, {"same-drawing"}, [object()]))
    with pytest.raises(ValueError, match="Duplicate drawing"):
        training.split_data([["one"], ["two"]], tmp_path)
