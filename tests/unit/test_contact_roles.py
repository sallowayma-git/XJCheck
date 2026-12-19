import json
from types import SimpleNamespace as NS

import pytest

from dwg_audit.audit.contact_roles import (
    _caption, _captions, _paired_row, _plate_axis, _row_hints, _symbols, open_contact,
)
from dwg_audit.audit.native_pin_binding import Pin


def drawing(point=lambda x, y: (x, y)):
    pins = [Pin(("F", "S", "owner"), marker, local, point(x, 0), [], {}, None)
            for marker, local, x in (("P", "47", 0), ("Q", "6", 12))]
    segments = {"a": (point(4, 0), point(0, 0)), "b": (point(8, 0), point(12, 0)),
                "c": (point(8, 0), point(4, -2))}
    return pins, segments


@pytest.mark.parametrize("transform", [
    lambda x, y: (x, y), lambda x, y: (-x + 10, y - 20), lambda x, y: (10 - 2 * y, -3 * x),
    lambda x, y: (x - y, y + x),
])
def test_roles_follow_the_hinge_not_handle_slot_order_or_orientation(transform):
    pins, segments = drawing(transform)
    for order in (pins, pins[::-1]):
        assert open_contact(order, {k: v[::-1] for k, v in segments.items()}) == {
            pins[0]: "fixed_contact", pins[1]: "blade_hinge"}
    segments["c"] = (transform(4, 0), transform(8, 2))
    assert open_contact(pins, segments) == {pins[1]: "fixed_contact", pins[0]: "blade_hinge"}


@pytest.mark.parametrize("damage", ["closed", "both", "gap", "away", "ambiguous", "coincident", "extra", "missing"])
def test_only_a_single_open_blade_qualifies(damage):
    pins, lines = drawing()
    if damage == "closed":
        lines["c"] = ((4, 0), (8, 0))
    elif damage == "both":
        lines["c"] = ((4, -2), (8, -2))
    elif damage == "gap":
        lines["c"] = ((4, -2), (8, .02))
    elif damage == "away":
        lines["c"] = ((8, 0), (12, -2))
    elif damage == "ambiguous":
        lines["b"] = ((12, 0), (0, 0))
    elif damage == "coincident":
        pins[1].point = pins[0].point
    elif damage == "extra":
        lines["d"] = lines["a"]
    else:
        del lines["a"]
    assert open_contact(pins, lines) is None


@pytest.mark.parametrize("damage", ["nested", "duplicate", "z", "nonfinite", "arc", "hidden"])
def test_reject_unsupported_or_nonplanar_symbol_body(damage):
    pins, lines = drawing()
    owner = pins[0].owner
    primitives = [NS(file_id="F", sheet_id="S", parent_handle="owner", nested_path="Q[owner]",
                     entity_handle=h, visible=True, source_entity_type="LINE", primitive_kind="LINE",
                     world_geometry_json=json.dumps(dict(start=[*a, 0], end=[*b, 0]))) for h, (a, b) in lines.items()]
    p = primitives[-1]
    if damage == "nested":
        p.nested_path += "/Q[D]"
    elif damage == "duplicate":
        primitives.append(p)
    elif damage in ("z", "nonfinite"):
        z = 2 if damage == "z" else float("nan")
        p.world_geometry_json = json.dumps(dict(start=[8, 0, z], end=[4, -2, z]))
    elif damage == "arc":
        p.primitive_kind = "ARC"
    else:
        p.visible = False
    shapes = _symbols(primitives, {owner: "Q[owner]"})
    assert not open_contact(pins, shapes.get(owner, {}))


def _text(handle, value):
    return NS(handle=handle, file_id="F", sheet_id="S", normalized_text=value, dxf_visible=True,
              entity_type="TEXT", source_block_name=None, height=2., raw_height=2.,
              text_geometry_json='{"corners":[[14,1],[19,1],[19,3],[14,3]]}')


def test_other_symbol_not_in_review_queue_can_contest_a_caption():
    first, second = drawing()[0][1], drawing()[0][0]
    second.point = (22, 0)
    second.owner = ("F", "S", "another")
    for pin in (first, second):
        pin.contacts = [{"wire_handle": "W"}]
    frame = dict(vertices=[[-1, -1], [30, -1], [30, 8], [-1, 8]], handle="frame")
    index = NS(frames={("F", "S"): [frame]}, line=lambda *_: ((12, 0), (22, 0)))
    text = _text("A", "断路器出口1")
    symbols = {first.owner: {first: "blade_hinge"}}
    assert _row_hints(index, symbols, [text])[first, "frame"][0]["handle"] == "A"
    symbols[second.owner] = {second: "fixed_contact"}
    assert not _row_hints(index, symbols, [text])
    text.raw_height = 1e-5
    assert not _caption(text, frame["vertices"], ((12, 0), (22, 0)))
    assert not _captions([{"text": "支路1"}, {"text": "Branch 2"}])
    assert not _captions([{"text": "支路1"}, {"text": "母联1"}])


def _part():
    def point(x, number, direction):
        return dict(insert_handle="I", instance_path="/I", file_id="F", sheet_id="S",
                    endpoint_identity="2n" + number, marker_handle="M" + number, port_number=number,
                    start_x=x - .5, end_x=x + .5, start_y=15., end_y=15., direction=direction,
                    validation=dict(handle_resolved=True, reciprocal_ok=True, stale_suspect=False, definition_path="/I"),
                    raw_xdata={"LD_SYMB1LIB_TERMPOINT": [(1000, number)]})
    return NS(file_id="F", sheet_id="S", insert_handle="I", instance_path="/I",
              validation=dict(handle_resolved=True, reciprocal_ok=True, stale_suspect=False),
              label=dict(resolved=True, normalized="2n"), ports=[point(20, "302", "向左"), point(40, "319", "向右")])


def test_placement_in_the_instance_coordinate_frame_never_requires_consecutive_numbers():
    part = _part()
    names = ["2n319", "2n302"]
    assert _paired_row(part, names, (1., 0.))["marker_handles"] == ["M319", "M302"]
    transform = json.dumps(dict(chain=[dict(matrix44=[[0,-2,0,0],[-2,0,0,0],[0,0,1,0],[0,0,0,1]])]))
    for p in part.ports:
        for side in ("start", "end"):
            p[side + "_x"], p[side + "_y"] = -2 * p[side + "_y"], -2 * p[side + "_x"]
    assert _paired_row(part, names, _plate_axis(transform))
    assert not _paired_row(part, names, (1., 0.))


@pytest.mark.parametrize("damage", ["duplicate", "intervening", "moved", "nested", "bad", "stale", "hidden",
                                   "direction", "z", "tilt", "mixed", "number"])
def test_structural_corroboration_requires_unique_current_instance(damage):
    part = _part()
    p = part.ports[0]
    if damage == "duplicate":
        part.ports.append(p.copy())
    elif damage == "intervening":
        part.ports.append(dict(p, endpoint_identity="2n395", start_x=29.5, end_x=30.5))
    elif damage == "moved":
        p.update(start_y=15.02, end_y=15.02)
    elif damage == "nested":
        p["validation"]["definition_path"] += "/child"
    elif damage == "bad":
        part.ports.append({})
    elif damage == "stale":
        part.validation["stale_suspect"] = True
    elif damage == "hidden":
        part.label["resolved"] = False
    elif damage == "direction":
        p["direction"] = "向右"
    elif damage == "z":
        assert _plate_axis('{"chain":[{"matrix44":[[1,0,0],[0,1,0],[0,0,1],[0,0,2]]}]}') is None
        return
    elif damage == "tilt":
        p["end_y"] += .05
    elif damage == "mixed":
        p["file_id"] = "Other"
    elif damage == "number":
        p["port_number"] = "314"
    assert _paired_row(part, ["2n302", "2n319"], (1., 0.)) is None
