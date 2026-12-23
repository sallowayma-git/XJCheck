import base64
import zlib
from types import SimpleNamespace

import numpy as np
import pytest

from dwg_audit.audit import port_reader
from dwg_audit.audit.port_features import (
    DEVICE_PATTERN, NEIGHBOUR_FEATURES, NEIGHBOURS, PATTERN_FEATURES, PORT_FEATURES, TEXT_FEATURES, TEXTS,
    FAR_DEVICES, padded_inputs,
)
from dwg_audit.audit.port_reader import (
    PortReaderNetwork, _best_text, _wire_ends, _wire_lines, bundled_network, compose_identity, decode_weights,
    encode_weights, read_unrecorded_sheets,
)
from dwg_audit.audit.rules import build_issues
from dwg_audit.domain.models import LineEntity, LineGroup, Pair, SheetRecord, TextItem
from dwg_audit.utils.config import DEFAULT_CONFIG


def _line(name, a, b, *, layer="CONNECT", visible=True, block=None, kind="LINE"):
    length = ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** .5
    return LineEntity(name, "S1", "F1", f"H{name}", kind, layer, *a, *b, length, 0, *a, *b,
                      source_block_name=block, dxf_visible=visible)


def _text(value, x, y, **kwargs):
    return TextItem(f"X{value}@{x},{y}", "S1", "F1", "H", "TEXT", value, value, True, "0", 0, 2.5,
                    x, y, x, y, x + 4, y + 2.5, **kwargs)


def _primitive(x, y, *, layer="0", parent="SYM"):
    return SimpleNamespace(parent_handle=parent, nested_path=f"/{parent}/1", layer=layer,
                           bbox_min_x=x, bbox_min_y=y, bbox_max_x=x + 2, bbox_max_y=y + 2)


@pytest.mark.parametrize("name, owner, identity", [
    ("101", "1n", "1n101"),
    ("2", "1CLP1", "1CLP1-2"),
    ("1QD5", "", "1QD5"),
    ("@1QD5*", "", "1QD5"),
    ("&101", "@1n", "1n101"),
    ("kk-1", None, "kk-1"),
    ("101", "", None),
    ("1C10LP1", "", None),
    ("1QD6~9", "", None),
    ("X7", "X5", None),
    ("1n", "", None),
    ("跳闸", "1n", None),
    ("", "1n", None),
    (None, None, None),
])
def test_compose_identity(name, owner, identity):
    assert compose_identity(name, owner) == identity


def test_equal_texts_add_up_and_none_wins_when_likeliest():
    names = ["101", "102", "101"]

    text, confidence = _best_text(np.array([.3, .4, .25, .05]), np.array([0, 1, 2]), names)
    assert (text, confidence) == (0, pytest.approx(.55))
    assert _best_text(np.array([.2, .2, .1, .5]), np.array([0, 1, 2]), names) == (None, .5)
    assert _best_text(np.array([1.]), np.array([], int), names) == (None, 1.)


def test_weights_round_trip_and_checksum():
    weights = {"a.weight": np.arange(6, dtype=np.float32).reshape(2, 3) / 4, "a.bias": np.array([.5, -1.])}
    shapes, data, checksum = encode_weights(weights)
    decoded = decode_weights(shapes, data, checksum)

    assert list(decoded) == list(weights)
    for name, value in weights.items():
        np.testing.assert_array_equal(decoded[name], value)
    with pytest.raises(ValueError, match="checksum"):
        decode_weights(shapes, data, "0" * 64)
    with pytest.raises(ValueError, match="checksum"):
        decode_weights(shapes, base64.b85encode(zlib.compress(b"\0\0")).decode(), checksum)


@pytest.mark.parametrize("tokens", [0, 1])
def test_bundled_network_gives_probabilities(tokens):
    inputs = padded_inputs([np.zeros((tokens, TEXT_FEATURES))], [np.zeros(PORT_FEATURES)],
                           [np.zeros((tokens, NEIGHBOUR_FEATURES))])

    for head in bundled_network().read(inputs):
        assert np.isfinite(head).all()
        assert head.sum(-1) == pytest.approx(1)


def test_numpy_network_matches_the_torch_twin():
    torch = pytest.importorskip("torch")
    model = pytest.importorskip("tools.port_reader.model")
    torch.manual_seed(0)
    twin = model.PortReader(TEXT_FEATURES, PORT_FEATURES, NEIGHBOUR_FEATURES).eval()
    network = PortReaderNetwork({name: value.numpy() for name, value in twin.state_dict().items()})
    random = np.random.default_rng(0)
    rows, width = 8, TEXTS + FAR_DEVICES
    inputs = dict(f=random.normal(size=(rows, width, TEXT_FEATURES)).astype(np.float32),
                  mk=random.random((rows, width)) < .5,
                  p=random.normal(size=(rows, PORT_FEATURES)).astype(np.float32),
                  n=random.normal(size=(rows, NEIGHBOURS, NEIGHBOUR_FEATURES)).astype(np.float32),
                  nk=random.random((rows, NEIGHBOURS)) < .5)
    inputs["mk"][:, 0] = True

    with torch.no_grad():
        expected = twin(*(torch.from_numpy(inputs[key]) for key in model.INPUT_KEYS))
    for mine, theirs in zip(network.logits(**inputs), expected):
        np.testing.assert_allclose(mine, theirs.numpy(), rtol=0, atol=1e-4)


def _free(ends):
    return sorted((end.line.line_id, end.side) for end in ends)


def test_wire_ends_join_touching_lines_but_not_crossings():
    ends, nets = _wire_ends([_line("A", (0, 0), (10, 0)), _line("B", (10, 0), (10, 10))], [])
    assert _free(ends) == [("A", 0), ("B", 1)] and nets[0] == nets[1]

    ends, nets = _wire_ends([_line("A", (0, 0), (20, 0)), _line("B", (10, 0), (10, 10))], [])
    assert _free(ends) == [("A", 0), ("A", 1), ("B", 1)] and nets[0] == nets[1]

    ends, nets = _wire_ends([_line("A", (0, 0), (20, 0)), _line("B", (10, -10), (10, 10))], [])
    assert len(ends) == 4 and nets[0] != nets[1]


def test_wire_ends_find_the_symbol_drawn_there():
    primitives = [_primitive(10.5, -1), _primitive(-2.5, -1, layer="connect", parent="WIRE")]

    ends, _ = _wire_ends([_line("A", (0, 0), (10, 0))], primitives)

    assert {end.side: end.insert for end in ends} == {0: None, 1: "SYM"}


def _ids(lines, grouped=()):
    groups = [LineGroup("G", "S1", "F1", 0, 0, 1, 0, 1, 1, list(grouped))] if grouped else []
    return [line.line_id for line in _wire_lines(lines, groups)]


def _plain(name, layer, **kwargs):
    return _line(name, (0, 0), (10, 0), layer=layer, **kwargs)


def test_wire_lines_prefer_the_connect_layer():
    lines = [_plain("C", "Connect"), _plain("G", "W"), _plain("H", "CONNECT", visible=False),
             _plain("I", "CONNECT", block="blk")]

    assert _ids(lines, grouped=["G"]) == ["C"]


def test_wire_lines_fall_back_to_the_grouped_layer():
    lines = [_plain("A", "W"), _plain("B", "W"), _plain("C", "W"), _plain("D", "other"),
             _plain("E", "W", visible=False), _plain("F", "W", block="blk"), _plain("G", "W", kind="LWPOLYLINE")]

    assert _ids(lines, grouped=["A", "B", "D"]) == ["A", "B", "C"]
    assert _ids([_plain("A", "0"), _plain("B", "0")], grouped=["A"]) == ["A"]
    assert _ids([_plain("A", "0")]) == []


class _Network:
    """Reads the nearest text as the name and, for a bare number, the nearest device label as its owner."""

    version = "fake-1"

    def __init__(self, confidence=1.0):
        self.confidence = confidence

    def read(self, inputs):
        rows, patterns = len(inputs["p"]), TEXT_FEATURES - PATTERN_FEATURES
        names, owners = (np.zeros((rows, TEXTS + FAR_DEVICES + 1)) for _ in range(2))
        kinds = np.zeros((rows, 5))
        for row in range(rows):
            names[row, 0], names[row, -1] = self.confidence, 1 - self.confidence
            owner = -1
            if inputs["f"][row, 0, patterns:patterns + 2].any():  # a bare number
                labels = [slot for slot in np.flatnonzero(inputs["mk"][row])
                          if inputs["f"][row, slot, patterns + DEVICE_PATTERN]]
                owner = min(labels, key=lambda slot: inputs["f"][row, slot, 12], default=-1)
            owners[row, owner] = self.confidence
            owners[row, -1 if owner != -1 else 0] += 1 - self.confidence
            kinds[row, 0 if owner == -1 else 1] = 1
        return names, owners, kinds


def _strip(value, x=10, y=10):
    return [_text(value, x, y + .5)]


def _pin(number="101", x=60, y=10, label="1n"):
    return [_text(number, x, y + .5), _text(label, x, y + 5)]


WIRE = [_line("W", (10, 10), (60, 10))]


def _read(texts, *, wires=WIRE, pairs=(), confidence=1.0, ports=()):
    page = SimpleNamespace(file_id="F1", sheet_id="S1", sheet_order=1)
    groups = [LineGroup(f"G{line.line_id}", "S1", "F1", line.start_x, line.start_y, line.end_x, line.end_y,
                        line.length, 1, [line.line_id]) for line in wires]
    pairs = list(pairs)
    added = read_unrecorded_sheets([page], texts, list(wires), [], SimpleNamespace(ports=list(ports)), groups,
                                   pairs, network=_Network(confidence))
    read = [pair for pair in pairs if pair.evidence.get("source") == "port_reader"]
    assert added == len(read)
    return read, pairs, groups


def _engine(left, right, *, status="review", line="W", name="E", **kwargs):
    return Pair(name, f"G{line}", "S1", "F1", None, left, right, .99, status, "fixture", **kwargs)


def test_a_confident_reading_appends_a_pair_along_the_net():
    wires = [_line("A", (30, 30), (60, 30)), _line("M", (30, 10), (30, 30)), _line("Z", (10, 10), (30, 10))]

    (pair,), _, groups = _read(_strip("1QD5") + _pin(y=30), wires=wires)

    assert (pair.left_value, pair.right_value, pair.status) == ("1QD5", "1n101", "pass")
    assert pair.evidence["source"] == "port_reader"
    assert pair.evidence["network_reading"]["version"] == "fake-1"
    assert [segment["line_id"] for segment in pair.evidence["wire_path"]["segments"]] == ["Z", "M", "A"]
    assert groups[-1].member_line_ids == ["Z", "M", "A"] and groups[-1].line_group_id == pair.line_group_id


def test_recorded_sheets_and_unsure_readings_stay_silent():
    texts = _strip("1QD5") + _pin()

    assert not _read(texts, ports=[SimpleNamespace(file_id="F1", sheet_id="S1")])[0]
    assert not _read(texts, confidence=.97)[0]
    assert _read(texts, confidence=.985)[0]


def test_an_agreeing_review_pair_lowers_the_bar_and_gives_way():
    old = _engine("1QD5", "101")

    (pair,), _, _ = _read(_strip("1QD5") + _pin(), pairs=[old], confidence=.6)

    assert old.status == "discard" and old.evidence["superseded_by"] == pair.pair_id


@pytest.mark.parametrize("confidence, added", [(.6, 0), (1.0, 1)])
def test_an_incompatible_review_pair_stays(confidence, added):
    old = _engine("1QD5", "102")

    read, _, _ = _read(_strip("1QD5") + _pin(), pairs=[old], confidence=confidence)

    assert len(read) == added and old.status == "review"


def test_a_wire_an_engine_passed_is_left_alone():
    assert not _read(_strip("1QD5") + _pin(), pairs=[_engine("1QD5", "1n999", status="pass")])[0]


def test_names_already_passed_add_nothing_but_retire_the_review_pair():
    passed = _engine("1n101", "1QD5", status="pass", line="elsewhere", name="P")
    old = _engine("1QD5", "101")

    read, _, _ = _read(_strip("1QD5") + _pin(), pairs=[passed, old])

    assert not read and old.status == "discard" and old.evidence["superseded_by"] == "P"


def test_one_terminal_read_with_and_without_its_device_is_no_connection():
    assert not _read(_strip("BD20") + _strip("1nBD20", 60))[0]


def test_three_names_or_an_unread_end_add_nothing():
    branch = WIRE + [_line("X", (35, 10), (35, 40))]

    assert not _read(_strip("1QD5") + _pin() + _strip("1QD6", 35, 40), wires=branch)[0]
    assert not _read(_strip("1QD5") + _strip("跳闸", 60))[0]
    assert _read(_strip("1QD5") + _pin() + _strip("1QD5", 35, 40), wires=branch)[0]


@pytest.mark.parametrize("texts, kind, unverified", [
    (_strip("1QD5") + _strip("1QD6", 60), "bridge_mapping", None),
    (_strip("1QD5") + _strip("2QD7", 60), "ordinary_pair", True),
    (_strip("1QD5") + _pin(), "wire_component_mapping", None),
])
def test_pair_kind_follows_the_two_ends(texts, kind, unverified):
    (pair,), _, _ = _read(texts)

    assert pair.pair_kind == pair.evidence["pair_kind"] == kind
    assert pair.evidence.get("terminal_side_unverified") is unverified


def _many_to_one(pairs, groups=()):
    sheet = SheetRecord("S1", "F1", "a.dwg", 1, "1", "A", "二次原理图", "primary", "filename", True)
    return [issue for issue in build_issues(pairs, list(groups), [sheet], DEFAULT_CONFIG)
            if issue.rule_id == "R-MANY-TO-ONE"]


def test_a_strip_to_strip_reading_does_not_compete_with_the_other_side():
    (pair,), _, groups = _read(_strip("1QD5") + _strip("2QD7", 60))
    table = Pair("T", None, "S1", "F1", None, "3XD1", "2QD7", .98, "pass", "table", [], "high",
                 {"source": "table_mapping"}, pair_kind="table_mapping")

    assert not _many_to_one([pair, table], groups)
    del pair.evidence["terminal_side_unverified"]
    assert _many_to_one([pair, table], groups)


def test_device_pins_read_onto_one_terminal_are_judged_like_engine_wire_pairs():
    # The terminal is on the right so it is the shared right value of both pairs.
    wires = [_line("A", (10, 10), (60, 10)), _line("B", (10, 40), (60, 40))]
    texts = _pin("101", 10) + _strip("1QD5", 60) + _pin("102", 10, 40) + _strip("1QD5", 60, 40)

    read, _, groups = _read(texts, wires=wires)

    assert sorted((pair.left_value, pair.right_value) for pair in read) == [("1n101", "1QD5"), ("1n102", "1QD5")]
    engine = [_engine(value, "1QD5", status="pass", name=value, pair_kind="wire_component_mapping",
                      confidence_bucket="high", evidence={"source": "wire_component_mapping"})
              for value in ("1n101", "1n102")]
    # Many-to-one compares ordinary and structured pairs only; wire_component_mapping pairs are neither.
    assert _many_to_one(read, groups) == _many_to_one(engine) == []
    for pair in engine:
        pair.pair_kind = "ordinary_pair"
    assert _many_to_one(engine)
