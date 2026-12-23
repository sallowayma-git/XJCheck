"""Synthetic checks: names never reach the features, erased names become "none", identities compose."""

from types import SimpleNamespace

import numpy as np
import pytest

from tools.port_reader.dataset import build_arrays
from tools.port_reader.evaluate import compose_identity


def _text(text_id, value, x, y):
    return SimpleNamespace(text_id=text_id, sheet_id="S1", text=value, dxf_visible=True, height=2.5, rotation_deg=0,
                           bbox_min_x=x, bbox_min_y=y, bbox_max_x=x + 4, bbox_max_y=y + 2.5, text_geometry_json=None)


def _project(definition, handle):
    """Two terminals of one symbol beside their printed names; ``handle`` renames every handle and record id."""
    ports, native = [], []
    for number, y in (("101", 10), ("102", 20)):
        port_id = f"{handle}-P{number}"
        ports.append({"sheet_id": "S1", "port_id": port_id, "insert_handle": f"{handle}-I", "definition": definition,
                      "coverage_status": "connected_unresolved", "contact_observed": True, "in_audit_scope": True,
                      "producer_ids": [port_id], "coordinates": [[10, y], [9, y]]})
        native.append(SimpleNamespace(
            record_id=port_id, file_id="F1", category="装置端子", endpoint_identity=f"1n{number}",
            label={"resolved": True, "text_id": "D", "value": "1n", "normalized": "1n"},
            pin={"resolved": True, "text_id": number, "value": number},
            start_x=10, start_y=y, end_x=9, end_y=y))
    primitive = SimpleNamespace(
        sheet_id="S1", layout_name="Model", visible=True, nested_path=f"/{handle}-I/1", entity_handle=f"{handle}-E",
        parent_handle=f"{handle}-I", primitive_kind="line", layer="0",
        bbox_min_x=6, bbox_min_y=5, bbox_max_x=10, bbox_max_y=25)
    wire = {"sheet_id": "S1", "layer": "CONNECT", "coordinates": [[10, 10], [30, 10]]}
    texts = [_text("101", "101", 11, 10), _text("102", "102", 11, 20), _text("D", "1n", 7, 26)]
    return SimpleNamespace(ports=ports, wires=[wire], native_ports=native, texts=texts, primitives=[primitive])


def test_block_names_and_handles_do_not_change_the_arrays():
    first, second = build_arrays(_project("KF_TERM", "A"), 0), build_arrays(_project("other", "Z9"), 0)

    for key in ("f", "mk", "p", "n", "nk", "y"):
        assert first[key].tobytes() == second[key].tobytes(), key
    assert first["tx"] == second["tx"]
    assert [first["tx"][row][first["y"][row, 0]] for row in range(2)] == ["101", "102"]
    assert [first["tx"][row][first["y"][row, 1]] for row in range(2)] == ["1n", "1n"]


def test_an_erased_name_is_masked_and_trained_as_none():
    train = pytest.importorskip("tools.port_reader.train")
    batch, width = 2000, 30
    features = np.ones((batch, width, 28), np.float32)
    mask = np.ones((batch, width), bool)
    name, owner = np.full(batch, 3), np.full(batch, 5)
    name[:100], owner[:100] = width, train.IGNORE  # rows whose port has no name

    new_features, new_mask, new_name = train.augment(np.random.default_rng(0), features, mask, name, owner)

    erased = (name == 3) & (new_name == width)
    assert 0 < erased.sum() < batch / 4
    assert not new_mask[erased, 3].any()
    assert new_mask[(name == 3) & ~erased, 3].all()
    assert (new_name[~erased] == name[~erased]).all()
    assert new_mask[100:, 5].all()
    assert mask.all() and (features == 1).all()  # inputs are left alone
    assert (new_features[:, :, 12:] == 1).all()


def test_targets_turn_a_missing_name_into_none_and_ignore_a_missing_owner():
    train = pytest.importorskip("tools.port_reader.train")
    name, owner, kind = train.targets(np.array([[2, 4, 1], [-1, -1, -2], [-3, -4, 0], [-2, -2, -2]]), 30)

    assert name.tolist() == [2, 30, 30, train.IGNORE]
    assert owner.tolist() == [4, 30, train.IGNORE, train.IGNORE]
    assert kind.tolist() == [1, train.IGNORE, 0, train.IGNORE]


@pytest.mark.parametrize("name, owner, identity", [
    ("101", "1n", "1n101"),
    ("1n101", "1n", "1n101"),
    ("101", None, "?101"),
    ("kk-1", None, "kk-1"),
    (None, "1n", ""),
])
def test_identity_is_owner_plus_number(name, owner, identity):
    assert compose_identity(name, owner) == identity


def test_exported_module_decodes_to_the_same_weights():
    pytest.importorskip("torch")
    from dwg_audit.audit.port_reader import decode_weights
    from tools.port_reader.export import module_source

    weights = {"a.weight": np.arange(600, dtype=np.float32).reshape(20, 30) / 8, "a.bias": np.array([.5, -1.])}
    module = {}
    exec(module_source(weights, "port-reader-test"), module)

    decoded = decode_weights(module["SHAPES"], module["DATA"], module["SHA256"])
    assert module["VERSION"] == "port-reader-test" and list(decoded) == list(weights)
    for name, value in weights.items():
        np.testing.assert_array_equal(decoded[name], value)
