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
    ([_pair("KK-1", "other")], "other_partner"),
])
def test_without_corroboration_on_another_sheet_status_stays(pairs, note):
    _, ports, _ = _build([_terminal()], blocks=[_block()], pairs=pairs)

    assert ports["T"]["coverage_status"] == "connected_unresolved"
    assert ports["T"]["recognition"]["status"] == note


def test_same_sheet_pair_does_not_corroborate_a_block_pin_but_proves_the_drawn_pair():
    _, ports, _ = _build([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n101", sheet="S1")])

    assert "recognition" not in ports["T"]
    assert ports["T"]["relations"][-1]["kind"] == "drawn_pair"


def test_range_name_matches_its_members():
    assert _status([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n100~102")]) == "project_relation"
    assert _status([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n1~102")]) == "connected_unresolved"


def test_branch_to_a_second_end_limits_the_wires_but_a_bare_crossing_does_not_connect():
    pairs = [_pair("KK-1", "1n101")]
    other = _port("O", "W2", (15, 15), side=1)
    branch = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (15, 15))]
    crossing = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 5), (15, 15))]

    _, ports, rows = _build([_terminal(), other], branch, blocks=[_block()], pairs=pairs)
    assert ports["T"]["relations"][-1]["kind"] == "drawn_pair"
    assert rows["W1"]["coverage_status"] == "project_relation"
    assert rows["W2"]["coverage_status"] != "project_relation"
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
        "confirmed_elsewhere": {}, "device_internal": {}, "drawn_pair": {}, "native_block_pin": {},
        "no_external_connection": {}, "paired_on_sheet": {}, "unnamed_equipment": {}}


def _local(left="1n101", right="far", *, at=(10, 16), name="m", sheet="S1", **kwargs):
    pair = _pair(left, right, sheet=sheet, name=name, **kwargs)
    pair.left_coord_x, pair.left_coord_y = at
    return pair


def test_passed_pair_printed_beside_the_port_resolves_it():
    result, ports, wires = _build([_terminal()], pairs=[_local()])

    assert ports["T"]["relations"] == [{"class": "project_relation", "kind": "paired_on_sheet", "id": "m",
                                        "status": "pass", "peer": "far", "sheet_id": "S1"}]
    assert ports["T"]["coverage_status"] == wires["W1"]["coverage_status"] == "project_relation"
    assert result.summary["native_block_recognition"]["paired_on_sheet"] == {"ports": 1, "wires": 1}


def test_paired_on_sheet_takes_the_nearest_pair_and_works_without_a_walkable_net():
    pairs = [_local(name="a", right="x", at=(10, 18)), _local(name="b", right="y", at=(10, 12))]
    _, ports, _ = _build([_terminal()], pairs=pairs)
    assert ports["T"]["relations"][-1]["id"] == "b"

    wires = [_wire(f"W{i + 1}", (10 + i, 10), (11 + i, 10)) for i in range(401)]
    assert _status([_terminal()], wires, pairs=[_local()]) == "project_relation"


@pytest.mark.parametrize("ports, pairs", [
    ([_terminal()], [_local(at=(10, 23))]),  # too far
    ([_terminal()], [_local(sheet="S2")]),
])
def test_paired_on_sheet_refuses(ports, pairs):
    assert _status(ports, pairs=pairs) == "connected_unresolved"


@pytest.mark.parametrize("y", [15, 22])  # same name: nearer, tied
def test_paired_on_sheet_is_blocked_only_by_a_contacted_rival(y):
    ports = [_terminal(), _terminal("O", "W2", (10, y))]
    drawn = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (10, y), (5, y))]

    assert _status(ports, drawn, pairs=[_local()]) == "connected_unresolved"
    assert _status(ports, pairs=[_local()]) == "project_relation"  # W2 is not drawn: no observed contact


def _review(left="1n101", right="XD9"):
    return _pair(left, right, sheet="S1", name="r", status="review",
                 evidence={"superworks": {"left": {"port_ids": ["T"], "value": left}}})


def test_pair_contradicting_the_review_pair_is_refused():
    assert _status([_terminal()], pairs=[_local(), _review()]) == "review_only"
    assert _status([_terminal()], pairs=[_local(right="XD9"), _review()]) == "project_relation"


def test_review_pair_confirmed_on_another_sheet():
    pairs = [_review(), _pair("XD9", "1n101", sheet="S3", name="c"), _pair("1n101", "XD9", name="b")]
    _, ports, wires = _build([_terminal()], pairs=pairs)

    assert ports["T"]["relations"][-1] == {"class": "project_relation", "kind": "confirmed_elsewhere", "id": "b",
                                           "status": "pass", "peer": "XD9", "sheet_id": "S2"}
    assert ports["T"]["coverage_status"] == wires["W1"]["coverage_status"] == "project_relation"


@pytest.mark.parametrize("other", [_pair("1n101", "XD8"), _pair("1n101", "XD9", sheet="S1", name="s")])
def test_review_pair_needs_the_same_two_ends_on_another_sheet(other):
    _, ports, _ = _build([_terminal()], pairs=[_review(), other])

    assert all(r["kind"] != "confirmed_elsewhere" for r in ports["T"]["relations"] if "kind" in r)
    assert ports["T"]["coverage_status"] != "project_relation"


@pytest.mark.parametrize("printed", ["@ 1-42TD26", "1-42TD26 @", "* 1-42TD26", "1-42TD-26"])
def test_sheet_markers_and_letter_digit_hyphens_do_not_distinguish_names(printed):
    terminal = _terminal(identity="1-42TD26")
    assert _status([terminal], pairs=[_local(printed)]) == "project_relation"
    assert _status([terminal], pairs=[_local("142TD26")]) == "connected_unresolved"


def test_element_pin_stays_internal_on_a_large_or_loose_net():
    ports, wires = _chain(9)
    _, rows, lines = _build(ports, wires)
    assert rows["E"]["relations"][0]["id"].startswith("XDN:")
    assert rows["T"]["coverage_status"] == "connected_unresolved"
    assert lines["W9"]["coverage_status"] == "audit_only"

    loose = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (15, 15))]
    result, rows, lines = _build([_terminal(), _element()], loose)
    assert rows["E"]["coverage_status"] == "audit_only"
    assert result.summary["ports"]["excluded_internal"] == 1
    assert lines["W1"]["coverage_status"] == "connected_unresolved"


def test_element_pin_refuses_another_owner_or_a_contradiction():
    other = [_terminal(), _element(identity="2n5"), _terminal("O", "W1", (15, 10), identity="2n1", label="2n")]
    review = _pair("1n7", "XD9", sheet="S1", name="r", status="review",
                   evidence={"superworks": {"left": {"port_ids": ["E"], "value": "1n7"}}})

    assert _build(other)[1]["E"]["coverage_status"] == "connected_unresolved"
    assert _build([_terminal(), _element()], pairs=[review])[1]["E"]["coverage_status"] == "review_only"


def test_element_pin_is_internal_whatever_its_net_reaches_but_the_terminal_is_not():
    ports = [_terminal(), _element(), _terminal("O", "W1", (15, 10), identity="2n1", label="2n")]
    _, rows, lines = _build(ports)
    assert rows["E"]["relations"][0]["kind"] == "device_internal"
    assert rows["T"]["coverage_status"] == lines["W1"]["coverage_status"] == "connected_unresolved"

    wires = [_wire(f"W{i + 1}", (10 + i, 10), (11 + i, 10)) for i in range(401)]  # too large to walk
    _, rows, lines = _build([_terminal(), _element(point=(11, 10))], wires)
    assert rows["E"]["coverage_status"] == "audit_only"
    assert rows["T"]["coverage_status"] == lines["W1"]["coverage_status"] == "connected_unresolved"


def _far(name="O", wire="W1", point=(20, 10), identity="far"):
    return _port(name, wire, point, identity=identity, side=1)


def test_drawn_pair_resolves_port_and_closed_net():
    result, ports, wires = _build([_terminal(), _far()], pairs=[_pair("far", "1n101")])

    assert ports["T"]["relations"] == [{"class": "project_relation", "kind": "drawn_pair", "id": "p",
                                        "status": "pass", "peer": "far", "sheet_id": "S2"}]
    assert wires["W1"]["coverage_status"] == "project_relation"
    assert result.summary["native_block_recognition"]["drawn_pair"]["ports"] >= 1


def test_drawn_pair_refuses_another_partner_or_a_contradiction_and_keeps_to_its_own_wire():
    assert _status([_terminal(), _far()], pairs=[_pair("1n101", "XD8")]) == "connected_unresolved"
    assert _status([_terminal(), _far()], pairs=[_pair("1n101", "far"), _review()]) == "review_only"

    wires = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (15, 15))]
    _, ports, rows = _build([_terminal(), _far(), _far("P", "W2", (15, 15), "far2")], wires,
                            pairs=[_pair("1n101", "far")])
    assert ports["T"]["coverage_status"] == rows["W1"]["coverage_status"] == "project_relation"
    assert rows["W2"]["coverage_status"] != "project_relation"


def _named_by_label(label):
    reference = _terminal("O", "W2", (50, 50), identity="1-1n101", label="1-1n")
    return [_terminal(identity=None, label=label), reference]


def test_terminal_label_with_a_known_device_prefix_is_its_identity():
    assert _status(_named_by_label("1-1n508"), pairs=[_local("1-1n508")]) == "project_relation"


@pytest.mark.parametrize("label", ["9-9n508", "1-1nA", "1-1n5-8"])  # unknown prefix, no digits, extra text
def test_terminal_label_without_the_known_shape_gives_no_identity(label):
    assert _status(_named_by_label(label), pairs=[_local(label)]) == "connected_unresolved"


def test_element_without_a_name_and_the_terminal_reaching_it_are_unnamed_equipment():
    result, ports, wires = _build([_terminal(), _element(label="")])

    assert [p["relations"][0]["kind"] for p in ports.values()] == ["unnamed_equipment"] * 2
    assert ports["T"]["relations"][0]["id"].startswith("XUE:")
    assert wires["W1"]["coverage_status"] == "audit_only"
    assert result.summary["ports"]["eligible_observed"] == 2
    assert result.summary["ports"]["excluded_internal"] == 0


def test_unnamed_equipment_refuses_names_extra_terminals_and_loose_nets():
    assert _status([_terminal(), _element(label="CT")]) == "connected_unresolved"
    named = _terminal("N", point=(15, 10), identity="1n102")
    assert _status([_terminal(), _element(label=""), named]) == "connected_unresolved"
    loose = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (15, 10), (15, 15))]
    _, ports, _ = _build([_terminal(), _element(label="")], loose)
    assert (ports["T"]["coverage_status"], ports["E"]["coverage_status"]) == ("connected_unresolved", "audit_only")


def test_ground_is_unnamed_equipment_even_with_a_name_unless_contradicted():
    ground = _port("T", "W1", (10, 10), identity="GND1", category="接地", label="PE")
    review = _review("GND1")

    assert _status([ground]) == "audit_only"
    assert _status([ground], pairs=[review]) == "review_only"


_PAIRED_SIDE = _pair("1n101", "far", sheet="S1", name="x",
                     evidence={"superworks": {"left": {"port_ids": ["P"], "value": "1n101"}}})


def _two_sided(identity="1n101", *, extra=(), blocks=(), pairs=()):
    """One device terminal symbol: P is paired on W1, T leads along W2."""
    paired = _terminal("P", identity="1n101")
    inner = _terminal(wire="W2", point=(10, 20), identity=identity)
    inner.instance_path, inner.insert_handle, inner.marker_handle = "/P", "P", "M2"
    wires = [_wire("W1", (10, 10), (20, 10)), _wire("W2", (10, 20), (20, 20))]
    _, ports, rows = _build([paired, inner, *extra], wires, blocks=blocks, pairs=[_PAIRED_SIDE, *pairs])
    assert ports["P"]["coverage_status"] == "project_relation"
    return ports, rows


def test_other_side_of_a_paired_device_terminal_is_internal_and_keeps_its_wire():
    ports, rows = _two_sided()

    assert ports["T"]["coverage_status"] == "audit_only"
    assert [r["kind"] for r in ports["T"]["relations"]] == ["device_internal"]
    assert ports["T"]["relations"][0]["id"].startswith("XDN:")
    assert rows["W2"]["coverage_status"] == "connected_unresolved"
    assert all(r.get("kind") != "device_internal" for r in rows["W2"]["relations"])


@pytest.mark.parametrize("case", [
    {"identity": "1n102"},
    {"extra": [_port("O", "W2", (20, 20), identity="XD-1", category="端子", side=1)]},
    {"extra": [_terminal("O", "W2", (20, 20), identity="2n5", label="2n", side=1)]},
    {"blocks": [_block(pins=(((20, 20), "1"),))]},
])
def test_other_side_rule_refuses_another_identity_a_terminal_elsewhere_or_a_foreign_pin(case):
    ports, _ = _two_sided(**case)

    assert ports["T"]["coverage_status"] == "connected_unresolved"


def test_other_side_rule_refuses_a_net_too_large_to_walk(monkeypatch):
    monkeypatch.setattr("dwg_audit.audit.native_block_recognition._MAX_WALK", 0)

    assert _two_sided()[0]["T"]["coverage_status"] == "connected_unresolved"


def test_other_side_rule_refuses_a_contradicting_review_pair():
    ports, _ = _two_sided(pairs=[_review()])

    assert ports["T"]["coverage_status"] == "review_only"


def test_label_that_is_a_known_device_prefix_is_not_an_identity():
    ports = _named_by_label("1-1n2")
    carrier = _terminal("C", "W3", (70, 70), identity="1-1n2101", label="1-1n2")

    assert _status(ports, pairs=[_local("1-1n2")]) == "project_relation"  # only 1-1n is known: a full name
    assert _status([*ports, carrier], pairs=[_local("1-1n2")]) == "connected_unresolved"


def test_drawn_pair_drops_the_uncorroborated_pin_note():
    alone, ports, _ = _build([_terminal()], blocks=[_block()])
    assert ports["T"]["recognition"]["status"] == "uncorroborated"

    proven, ports, _ = _build([_terminal()], blocks=[_block()], pairs=[_pair("KK-1", "1n101", sheet="S1")])
    assert ports["T"]["relations"][-1]["kind"] == "drawn_pair"
    assert "recognition" not in ports["T"]
    assert alone.summary["native_block_recognition"]["native_block_pin"] == {"uncorroborated": 1}
    assert proven.summary["native_block_recognition"]["native_block_pin"] == {}
