import pytest

from dwg_audit.audit.native_block_recognition import recognize_native_blocks
from dwg_audit.audit.physical_coverage import build_physical_coverage
from dwg_audit.domain.models import LineEntity, Pair, SwPort, TextItem
from dwg_audit.extract.superworks_semantics import SuperworksData
from tests.unit.test_coverage import _artifacts


def _wire(handle, a, b):
    return LineEntity(f"L{handle}", "S1", "F1", handle, "LINE", "CONNECT", *a, *b, 1, 0, *a, *b, dxf_visible=True)


def _port(name, wire, point, *, identity=None, category="", label="", side=0):
    return SwPort(name, "S1", "F1", instance_path=f"/{name}", marker_handle="M", insert_handle=name,
                  start_x=point[0], start_y=point[1], end_x=point[0] - 1, end_y=point[1], endpoint_identity=identity,
                  category=category, label={"normalized": label, "resolved": bool(label)},
                  wire_contacts=[{"wire_handle": wire, "wire_side": side, "x": point[0], "y": point[1]}])


def _terminal(name="T", wire="W1", point=(10, 10), *, identity="1n101", label="1n", **kwargs):
    return _port(name, wire, point, identity=identity, category="装置端子", label=label, **kwargs)


def _element(name="E", wire="W1", point=(20, 10), *, label="1n", identity=None, side=1):
    return _port(name, wire, point, identity=identity, category="内部元件", label=label, side=side)


def _block(label="KK", pins=(((20, 10), "1"), ((20, 12), "2")), insert="B1"):
    return {"record_id": f"USY:{insert}", "file_id": "F1", "sheet_id": "S1", "insert_handle": insert,
            "block_name": "blk", "label_value": label, "label_resolved": True,
            "termpoints": [{"number": number, "a": (x, y), "b": (x + 1, y)} for (x, y), number in pins]}


def _text(value, x, y):
    return TextItem(f"X{value}@{x},{y}", "S1", "F1", "H", "TEXT", value, value, True, "0", 0, 2.5,
                    x, y, x, y, x + 1, y + 1)


def _pair(left, right, *, sheet="S2", name="p", status="pass", evidence=None):
    return Pair(name, "G9", sheet, "F1", None, left, right, 1.0, status, "fixture", evidence=evidence or {})


def _build(ports, wires=None, *, blocks=(), texts=(), pairs=()):
    artifacts = _artifacts(texts=list(texts))
    artifacts.lines = list(wires or [_wire("W1", (10, 10), (20, 10))])
    artifacts.superworks = SuperworksData(ports=list(ports), unregistered_symb2=list(blocks))
    artifacts.pairs = list(pairs)
    result = build_physical_coverage(artifacts)
    return result, {p["producer_ids"][0]: p for p in result.ports}, {w["handle"]: w for w in result.wires}


def _status(*args, **kwargs):
    return _build(*args, **kwargs)[1]["T"]["coverage_status"]


def test_corroborated_block_pin_resolves_port_and_wire():
    result, ports, wires = _build([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n101")])

    assert ports["T"]["coverage_status"] == wires["W1"]["coverage_status"] == "project_relation"
    assert ports["T"]["relations"] == [{"class": "project_relation", "kind": "native_block_pin", "id": "p",
                                        "status": "pass", "peer": "KK-1", "sheet_id": "S2"}]
    assert ports["T"]["recognition"]["number_source"] == "termpoint"
    assert "no_production_relation_for_contact" not in ports["T"]["reason_codes"]
    assert "no_production_relation_for_wire" not in wires["W1"]["reason_codes"]
    assert ports["T"]["wire_contacts"][0]["wire_coverage_status"] == "project_relation"
    assert result.summary["native_block_recognition"]["native_block_pin"] == {
        "corroborated": 1, "ports": 1, "wires": 1}


def test_printed_number_beats_reversed_termpoint_number():
    texts = [_text("2", 20.5, 10.5), _text("1", 20.5, 12.5)]
    _, ports, _ = _build([_terminal()], blocks=[_block()], texts=texts, pairs=[_pair("1n101", "KK-2")])

    note = ports["T"]["recognition"]
    assert (note["peer"], note["printed_number"], note["termpoint_number"], note["number_source"]) == (
        "KK-2", "2", "1", "printed")
    assert ports["T"]["coverage_status"] == "project_relation"


@pytest.mark.parametrize("texts, expected", [
    ([_text("2", 20.5, 10.3)], "project_relation"),
    ([_text("1", 20.5, 12.3)], "connected_unresolved"),  # only the other pin is printed
    ([_text("1", 20.5, 11)], "connected_unresolved"),  # one text, two pins
    ([_text("1", 20.5, 9), _text("2", 20.5, 11)], "connected_unresolved"),  # two numbers, one pin
])
def test_printed_numbers_that_are_partial_or_tied(texts, expected):
    pairs = [_pair("1n101", "KK-2"), _pair("1n101", "KK-1", name="q")]

    assert _status([_terminal()], blocks=[_block()], texts=texts, pairs=pairs) == expected


@pytest.mark.parametrize("pairs, note", [
    ([], "uncorroborated"),
    ([_pair("KK-1", "1n101", sheet="S1")], "uncorroborated"),
    ([_pair("KK-1", "other")], "other_partner"),
])
def test_without_corroboration_on_another_sheet_status_stays(pairs, note):
    _, ports, _ = _build([_terminal()], blocks=[_block()], pairs=pairs)

    assert ports["T"]["coverage_status"] == "connected_unresolved"
    assert ports["T"]["recognition"]["status"] == note


def test_range_name_matches_its_members():
    assert _status([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n100~102")]) == "project_relation"
    assert _status([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n1~102")]) == "connected_unresolved"


def test_branch_to_a_second_end_refuses_but_a_bare_crossing_does_not_connect():
    pairs = [_pair("KK-1", "1n101")]
    other = _port("O", "W2", (15, 15), side=1)
    branch = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (15, 15))]
    crossing = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 5), (15, 15))]

    assert _status([_terminal(), other], branch, blocks=[_block()], pairs=pairs) == "connected_unresolved"
    assert _status([_terminal(), other], crossing, blocks=[_block()], pairs=pairs) == "project_relation"


def test_oblique_joint_and_loose_end_limit_wire_relations():
    wires = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (25, 30))]
    _, ports, rows = _build([_terminal()], wires, blocks=[_block()], pairs=[_pair("KK-1", "1n101")])

    assert ports["T"]["coverage_status"] == "project_relation"
    assert rows["W1"]["coverage_status"] == "project_relation"
    assert rows["W2"]["coverage_status"] != "project_relation"


def test_review_relation_naming_another_end_blocks():
    review = _pair("1n101", "XD-9", sheet="S1", name="r", status="review",
                   evidence={"superworks": {"left": {"port_ids": ["T"], "value": "1n101"}}})

    assert _status([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n101"), review]) == "review_only"


def test_internal_network_is_audit_only_and_left_out_of_the_denominator():
    result, ports, wires = _build([_terminal(), _element()])

    assert [p["coverage_status"] for p in ports.values()] == ["audit_only", "audit_only"]
    assert wires["W1"]["coverage_status"] == "audit_only"
    assert ports["T"]["relations"][0]["id"].startswith("XDN:")
    assert result.summary["ports"]["excluded_internal"] == 2
    assert result.summary["wires"]["excluded_internal"] == 1


@pytest.mark.parametrize("other", [
    _element(label="2n"),
    _element(identity="1n205"),
    _terminal("E", point=(20, 10), identity="1n205", side=1),
])
def test_internal_rule_refuses_other_devices_and_terminal_jumpers(other):
    assert _status([_terminal(), other]) == "connected_unresolved"


def _chain(count):
    step = 10 / count
    wires = [_wire(f"W{i + 1}", (10 + i * step, 10), (10 + (i + 1) * step, 10)) for i in range(count)]
    return [_terminal(), _element(wire=f"W{count}")], wires


def test_internal_rule_needs_a_small_closed_net():
    assert _status(*_chain(7)) == "audit_only"
    assert _status(*_chain(8)) == "connected_unresolved"
    loose = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (15, 15))]
    assert _status([_terminal(), _element()], loose) == "connected_unresolved"


def test_internal_rule_refuses_a_net_with_a_project_relation_port():
    wires = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (15, 15))]
    paired = _element("P", "W2", (15, 15))
    pair = _pair("1n9", "far", sheet="S1", name="x",
                 evidence={"superworks": {"left": {"port_ids": ["P"], "value": "1n9"}}})
    _, ports, _ = _build([_terminal(), _element(), paired], wires, pairs=[pair])

    assert ports["P"]["coverage_status"] == "project_relation"
    assert ports["T"]["coverage_status"] == "connected_unresolved"


_STUB = [_wire("W1", (10, 10), (12, 10))]


def test_short_stub_has_no_external_connection_but_stays_in_the_denominator():
    result, ports, wires = _build([_terminal()], _STUB)

    assert ports["T"]["coverage_status"] == wires["W1"]["coverage_status"] == "audit_only"
    assert ports["T"]["relations"][0]["id"].startswith("XNE:")
    assert result.summary["ports"]["eligible_observed"] == 1
    assert result.summary["ports"]["excluded_internal"] == 0


def test_stub_is_refused_when_paired_elsewhere_long_or_ending_on_something():
    assert _status([_terminal()], _STUB, pairs=[_pair("1n101", "far")]) == "connected_unresolved"
    assert _status([_terminal()], [_wire("W1", (10, 10), (14, 10))]) == "connected_unresolved"
    assert _status([_terminal(), _port("O", "W1", (12, 10), side=1)], _STUB) == "connected_unresolved"
    assert _status([_terminal()], _STUB, blocks=[_block(pins=(((12, 10), "1"),))]) == "connected_unresolved"


def test_short_jumper_between_two_pins_of_one_block_is_not_a_stub():
    other = _port("T2", "W1", (12, 10), identity="1n102", category="装置端子", label="1n", side=1)
    other.instance_path, other.insert_handle, other.marker_handle = "/T", "T", "M2"

    assert _status([_terminal(), other], [_wire("W1", (10, 10), (12, 10))]) == "connected_unresolved"


def test_candidates_and_decided_ports_are_unchanged():
    def row(name, status, x):
        return {"port_id": name, "file_id": "F1", "sheet_id": "S1", "insert_handle": name, "producer_ids": [name],
                "endpoint_aliases": ["1n101"], "relations": [], "reason_codes": [], "coverage_status": status,
                "wire_contacts": [{"wire_handle": "W1", "x": x, "y": 10}]}

    for status in ("candidate", "project_relation", "local_only", "audit_only", "explicit_reserve", "unknown"):
        ports = [row("T", status, 10)]
        before = repr(ports)
        recognize_native_blocks(ports, [], superworks=SuperworksData(unregistered_symb2=[_block()]), texts=[],
                                relations=[{"pair_id": "p", "sheet_id": "S2", "left": "KK-1", "right": "1n101",
                                            "status": "pass", "project": True}])
        assert repr(ports) == before


def test_input_order_does_not_change_results():
    ports = [_terminal(), _element("E", "W3", (40, 10)), _terminal("T3", "W3", (30, 10), identity="1n103")]
    wires = [_wire("W1", (10, 10), (20, 10)), _wire("W3", (30, 10), (40, 10))]
    texts = [_text("2", 20.5, 10.5), _text("1", 20.5, 12.5)]
    pairs = [_pair("1n101", "KK-2"), _pair("KK-2", "1n101", sheet="S3", name="q")]

    def run(step):
        _, rows, lines = _build(ports[::step], wires[::step], blocks=[_block()], texts=texts[::step],
                                pairs=pairs[::step])
        return ({k: (v["coverage_status"], v["relations"], v.get("recognition")) for k, v in rows.items()},
                {k: (v["coverage_status"], v["relations"]) for k, v in lines.items()})

    assert run(1) == run(-1)
    assert run(1)[0]["T"][0] == "project_relation"


def test_sparse_superworks_is_accepted():
    artifacts = _artifacts(texts=[])
    artifacts.lines = list(_STUB)
    artifacts.superworks = None

    assert build_physical_coverage(artifacts).summary["native_block_recognition"] == {
        "device_internal": {}, "native_block_pin": {}, "no_external_connection": {}}
