"""Identity boundaries for anonymous and named SuperWORKS contacts."""

from types import SimpleNamespace

import ezdxf
import pytest

from dwg_audit.audit.native_pin_binding import NativePinIndex
from dwg_audit.extract.superworks_semantics import extract_superworks_semantics


def _drawing(damage=None):
    doc = ezdxf.new()
    msp = doc.modelspace()

    def xdata(entity, app, *tags):
        if app not in doc.appids:
            doc.appids.add(app)
        entity.set_xdata(app, list(tags))

    def ref(owner, app, target):
        xdata(owner, app, (1005, target.dxf.handle if hasattr(target, "dxf") else target))

    def marker(block, number, x):
        circle = block.add_lwpolyline([(x - .5, 0., 1.), (x + .5, 0., 1.)], format="xyb", close=True,
                                      dxfattribs={"invisible": 1})
        xdata(circle, "LD_SYMB1LIB_TERMPOINT", (1000, number))
        return circle

    body = doc.blocks.new("Contact-D")
    marker(body, "2", 0)
    marker(body, "1", -5)
    if damage == "duplicate_number":
        marker(body, "2", -3)
    if damage == "stacked_local":
        marker(body, "3", -.004)
    contact = msp.add_blockref(body.name, (10., 10.), dxfattribs={"xscale": -1., "rotation": 180.})
    label_app = "LD_SYMB2_LABEL"
    if damage != "absent":
        ref(contact, label_app, "FFFFF" if damage == "bad_label" else "0")
    if damage == "array":
        contact.dxf.column_count = 2
        contact.dxf.column_spacing = 10
    if damage in ("component", "opposite", "nonreciprocal", "borrowed"):
        name = msp.add_text("KA7", height=2, dxfattribs={"insert": (9., 15.)})
        ref(contact, label_app, name)
        ref(name, label_app, contact)
        label = msp.add_text("8", height=2, dxfattribs={"insert": (5. if damage == "opposite" else 10., 10.5)})
        ref(contact, "LD_SYMB2_TERM_TEXT_2", label)
        if damage != "nonreciprocal":
            ref(label, "LD_SYMB2_TERM_TEXT_2", contact)
        if damage == "borrowed":
            other = msp.add_blockref(body.name, (12., 17.))
            xdata(name, label_app, (1005, contact.dxf.handle), (1005, other.dxf.handle))

    terminal = doc.blocks.new("Socket-A")
    marker(terminal, "1", 3)
    marker(terminal, "2", 0)
    peer = msp.add_blockref(terminal.name, (20.004 if damage == "peer_gap" else 20., 10.))
    if damage == "stacked_peer":
        msp.add_blockref(terminal.name, (20.001, 10.))
    xdata(peer, "LD_SYMB2_SPECIAL", (1000, "装置端子"))
    group = msp.add_text("9n", height=2, dxfattribs={"insert": (4., 21.)})
    ref(peer, label_app, group)
    ref(group, label_app, peer)
    text = msp.add_text("703", height=2, dxfattribs={"insert": (20., 11.)})
    ref(peer, "LD_SYMB2_TERM_TEXT_1", text)
    ref(text, "LD_SYMB2_TERM_TEXT_1", peer)
    if damage != "missing_peer_ref":
        ref(peer, "LD_SYMB2_TERM_TEXT_2", "FFFFF" if damage == "dangling_peer" else
            "0" if damage == "zero_peer" else text)
        if damage != "broken_reverse":
            ref(text, "LD_SYMB2_TERM_TEXT_2", peer)

    def frame(label, x=1):
        polygon = msp.add_lwpolyline([(x, 1.), (27., 1.), (27., 20.), (x, 20.), (x, 1.)])
        ref(polygon, "LD_ GROUPPARTXRECT_TEXT", label)
        if damage != "no_frame_ref":
            ref(label, "LD_GROUPPARTXRECT_XRECT", polygon)
        return polygon

    another = msp.add_text("9n", height=2, dxfattribs={"insert": (4., 22.)})
    box = frame(another if damage == "same_name" else group, 6 if damage == "straddle" else 1)
    if damage == "overlap":
        frame(another)
    if damage == "elevated":
        box.dxf.elevation = 20
    if damage == "hidden":
        box.dxf.invisible = 1
    msp.add_text("KA99", dxfattribs={"insert": (10., 10.), "invisible": 1})
    height = 3. if damage == "wire_plane" else 0.
    start = 10.005 if damage == "gap" else 10.
    wire = msp.add_line((start, 10., height), (20., 10., height), dxfattribs={"layer": "other"})
    line = SimpleNamespace(handle=wire.dxf.handle, start_x=start, start_y=10., end_x=20., end_y=10.,
                           file_id="F", sheet_id="S", source_entity_type="LINE", source_block_name=None,
                           dxf_visible=damage != "wire_hidden")
    handle = contact.dxf.handle
    candidate = dict(file_id="F", sheet_id="S", definition=body.name, insert_handle=handle,
                     instance_path=f"{body.name}[{handle}]", coordinates=[[10., 10.]],
                     wire_contacts=[dict(wire_handle=wire.dxf.handle, wire_side=0, x=start, y=10.)],
                     reason_codes=["TARGET_WIRE_GEOMETRY_VERIFIED"])
    if damage == "nested":
        candidate["instance_path"] = "Parent[AB]/" + candidate["instance_path"]
    data = extract_superworks_semantics(doc, file_id="F", sheet_id="S")
    index = NativePinIndex(data, [line, line] if damage == "duplicate_line" else [line], {("F", "S")})
    return index.bind(candidate)


@pytest.mark.parametrize("damage", [None, "absent", "zero_peer"])
def test_geometry_recovers_local_slot_and_unique_frame_but_does_not_name_a_switch(damage):
    result = _drawing(damage)
    assert result["local_number"] == "2"
    assert result["label_reference"] == ("absent" if damage == "absent" else "zero")
    assert result["peer"]["identity"] == "9n703"
    assert result["device"]["value"] == "9n"
    assert result["device"]["source"] == "reciprocal_frame"
    assert "component" not in result and "identity" not in result


@pytest.mark.parametrize("damage", ["straddle", "overlap", "same_name", "bad_label", "no_frame_ref",
                                    "elevated", "hidden"])
def test_context_requires_one_planar_reciprocal_enclosure_and_the_same_label_handle(damage):
    result = _drawing(damage)
    assert result["peer"]["identity"] == "9n703"
    assert "device" not in result and "component" not in result


@pytest.mark.parametrize("damage", ["missing_peer_ref", "dangling_peer", "broken_reverse"])
def test_invalid_peer_slot_cannot_borrow_a_number(damage):
    result = _drawing(damage)
    assert result["relation"] == "physical_contact"
    assert "identity" not in result["peer"] and "device" not in result


@pytest.mark.parametrize("damage", ["nested", "array", "duplicate_number", "stacked_local"])
def test_marker_must_have_one_instance_and_one_local_slot(damage):
    assert _drawing(damage)["relation"] == "unresolved"


@pytest.mark.parametrize("damage", ["gap", "peer_gap", "stacked_peer", "wire_plane", "wire_hidden", "duplicate_line"])
def test_invalid_contacts_retain_only_the_local_slot(damage):
    result = _drawing(damage)
    assert result["relation"] == "pin_only" and result["local_number"] == "2"
    assert "peer" not in result


@pytest.mark.parametrize("damage", ["component", "opposite", "nonreciprocal", "borrowed"])
def test_engineering_pin_uses_its_own_slot_text_only(damage):
    result = _drawing(damage)
    if damage == "component":
        assert result["component"]["identity"] == "KA7-8"
        assert result["local_number"] == "2"
    else:
        assert "component" not in result
