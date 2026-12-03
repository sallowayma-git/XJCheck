from copy import deepcopy

import pytest

from dwg_audit.audit.native_branch_nets import NativeBranchNetEvidence
from dwg_audit.audit.native_branches import _endpoint_key, is_verified_native_reciprocal_branch
from dwg_audit.audit.recognition_coordinator import SharedRecognitionContext, finalize_evidence
from dwg_audit.audit.rules import _terminal_range_members, build_issues
from dwg_audit.audit.superworks_extractor import supersede_legacy_duplicates_of_sw
from dwg_audit.audit.table_extractor import extract_table_pairs
from dwg_audit.audit.terminal_identity import reconcile_backplate_identities
from dwg_audit.domain.models import LineGroup, Pair
from dwg_audit.utils.config import DEFAULT_CONFIG
from test_terminal_identity_contract import bundle, native


def native_relation(pair_id, source, target, *, port, raw=None, part=None, connection=None):
    part = part or source
    connection = connection or pair_id
    pair = Pair(
        pair_id, None, "S1", "F1", None, source, target, .99, "pass", "native",
        pair_kind="component_mapping", left_text_id=f"BODY-{part}", right_text_id=f"END-{connection}",
    )
    attach_geometry(pair, part, port, connection, raw or target)
    return pair


def attach_geometry(pair, part, port, connection, raw):
    pair.evidence.update(
        component_submode="superworks_connect_line_port", structured_source="component_mapping",
        native_resolution_state="RESOLVED", independent_pin_verification=True,
        electrical_union_eligible=False, ordinary_pair_eligible=False, logical_endpoint=pair.left_value,
        external_endpoint=pair.right_value, external_endpoint_split=pair.right_value,
        external_endpoint_raw=raw, external_endpoint_text_id=pair.right_text_id,
        component_body=part, component_body_text_id=pair.left_text_id, component_port=port,
        component_block_name=part, supporting_line_ids=[f"LINE-{connection}"],
    )
    pair.evidence["superworks"] = {
        "source": "superworks", "part_id": part, "instance_path": f"/{part}", "symbol_handle": part,
        "port_id": f"{part}:{port}", "port_number": port, "label_handle": f"BODY-{part}",
        "label_text_id": pair.left_text_id, "connection_handle": connection,
        "connection_text_id": pair.right_text_id, "connect_line_handle": f"HANDLE-{connection}",
        "connect_line_id": f"LINE-{connection}", "connect_line_geometry_unique": True,
    }


@pytest.mark.parametrize("damage", [None, "extra_incoming", "extra_outgoing", "duplicate_token",
                                    "another_port", "unverified", "line_ambiguity", "other_sheet",
                                    "schematic_continuation", "local_extra_wire", "other_backplate",
                                    "remote_external_wire", "other_instance_wire", "other_authoritative_native"])
def test_reciprocal_branch_requires_one_pin_and_exact_original_destinations(damage):
    continuation_cases = {"schematic_continuation", "local_extra_wire", "other_backplate",
                          "remote_external_wire", "other_instance_wire"}
    source = "1n431" if damage in continuation_cases else "3ZK-1"
    targets = ["3ZK-3", "2ZD-2"]
    label = ",".join(targets)
    incoming = [native_relation("A", targets[0], source, port="3", part="3ZK"),
                native_relation("B", targets[1], source, port="2")]
    outgoing = [native_relation(f"R{i}", source, target, port="1", raw=label, part="3ZK", connection="C")
                for i, target in enumerate(targets)]
    if damage == "extra_incoming":
        incoming.append(native_relation("EXTRA", "1ZK-8", source, port="8"))
    elif damage == "extra_outgoing":
        outgoing.append(native_relation("EXTRA", source, "2ZW-3", port="1"))
    elif damage == "duplicate_token":
        for pair in outgoing:
            pair.evidence["external_endpoint_raw"] = f"{label},{targets[0]}"
    elif damage == "another_port":
        outgoing[1].evidence["superworks"]["port_id"] = "3ZK:2"
    elif damage == "unverified":
        outgoing[1].evidence["independent_pin_verification"] = False
    elif damage == "line_ambiguity":
        outgoing[1].evidence["superworks"]["connect_line_geometry_unique"] = False
    elif damage == "other_sheet":
        for pair in outgoing:
            pair.sheet_id = "S2"
    elif damage in continuation_cases:
        target = "2ZW-3" if damage == "remote_external_wire" else "1n432"
        left = {"value": source, "category": "装置端子", "symbol_handle": "FIRST", "label_handle": "PLUGIN",
                "wire_touched": True, "validation": {"reciprocal_ok": True}}
        right = {**left, "value": target, "symbol_handle": "SECOND",
                 "label_handle": "OTHER" if damage == "other_instance_wire" else "PLUGIN"}
        extra = Pair("EXTRA", None, "S1" if damage == "local_extra_wire" else "S2",
                     "F1" if damage == "local_extra_wire" else "F2", None,
                     source, target, .99, "pass", "", pair_kind="wire_component_mapping",
                     evidence={"source": "superworks", "ordinary_pair_eligible": False,
                               "superworks": {"left": left, "right": right, "line_group_origin": "metadata_wire_reference"},
                               "view_scope": {"view": "component_diagram" if damage == "other_backplate" else "schematic"}})
        outgoing.append(extra)
    elif damage == "other_authoritative_native":
        extra = native_relation("EXTRA", source, "2ZW-3", port="1")
        extra.file_id, extra.sheet_id = "F2", "S2"
        outgoing.append(extra)

    assert is_verified_native_reciprocal_branch(
        incoming, [*incoming, *outgoing], source, authoritative_table=lambda _: False,
    ) is (damage in {None, "schematic_continuation"})


@pytest.mark.parametrize("damage", [None, "changed_raw", "missing_member", "different_instance", "conflicting_pin"])
def test_backplate_comma_cell_binds_each_destination_only_as_one_physical_row(damage):
    page, texts, _ = bundle()
    target_text = next(text for text in texts if text.text_id.endswith("END5"))
    target_text.normalized_text = target_text.text = "7UD1,7n4206"
    pairs, _ = extract_table_pairs(texts, [], [], [page], DEFAULT_CONFIG)
    assert len(pairs) == 4
    grouped = [pair for pair in pairs if pair.right_text_id == target_text.text_id]
    assert {pair.right_value for pair in grouped} == {"7UD1", "7n4206"}
    assert len({pair.left_text_id for pair in grouped}) == 1
    assert all(pair.evidence["table_mapping"]["right_endpoint_raw"] == target_text.text for pair in grouped)
    native_rows = []
    for index, table in enumerate(grouped):
        pair = native(table, independent=False, pair_id=f"N-{index}")
        attach_geometry(pair, "OWNER", "4205", "C", target_text.text)
        pair.evidence.update(independent_pin_verification=False, native_resolution_state="AMBIGUOUS")
        native_rows.append(pair)
    if damage == "changed_raw":
        for pair in native_rows:
            pair.evidence["external_endpoint_raw"] = "7n4206,7UD1"
    elif damage == "missing_member":
        pairs.remove(grouped[-1])
    elif damage == "different_instance":
        other = deepcopy(grouped[-1])
        other_pin = deepcopy(next(text for text in texts if text.text_id.endswith("PIN5")))
        other_pin.text_id, other_pin.handle = "OTHER-PIN", "OTHER:VIRTUAL:PIN5"
        texts.append(other_pin)
        other.left_text_id = other_pin.text_id
        other.evidence["table_mapping"]["middle_text_id"] = other_pin.text_id
        pairs.remove(grouped[-1])
        pairs.append(other)
    elif damage == "conflicting_pin":
        native_rows[0].left_value = native_rows[0].evidence["logical_endpoint"] = "7n4305"

    context = SharedRecognitionContext.create(texts)
    result = reconcile_backplate_identities([*pairs, *native_rows], context)
    result, _ = supersede_legacy_duplicates_of_sw(result, [])
    finalize_evidence(result, context)
    if damage is None:
        assert all(pair.status == "pass" and pair.evidence["physical_identity_binding"] for pair in native_rows)
        assert not any(issue.rule_id == "R-ONE-TO-MANY" for issue in build_issues(result, [], [page], DEFAULT_CONFIG))
    else:
        assert all(pair.status == "review" and not pair.evidence.get("physical_identity_binding") for pair in native_rows)
    if damage == "conflicting_pin":
        assert all(pair.status == "review" and pair.evidence["terminal_identity_conflicts"] for pair in grouped)


def _drawn_net_fixture():
    verified = {"handle_resolved": True, "reciprocal_ok": True, "stale_suspect": False}

    def line(sheet, handle, x1, y1, x2, y2):
        return {"file_id": sheet, "sheet_id": sheet, "line_id": handle, "handle": handle,
                "layer": "CONNECT", "dxf_visible": True,
                "start_x": x1, "start_y": y1, "end_x": x2, "end_y": y2}

    def port(sheet, marker, value, x, y, wire_handle, side):
        return {"record_id": marker, "insert_handle": marker, "marker_handle": f"MARK-{marker}",
                "port_number": "1", "file_id": sheet, "sheet_id": sheet, "category": "端子",
                "endpoint_identity": value, "validation": verified.copy(), "tolerance": .6,
                "start_x": x, "start_y": y - .5, "end_x": x, "end_y": y + .5,
                "wire_contacts": [{"wire_handle": wire_handle, "wire_side": side, "x": x, "y": y}]}

    def wire(name, line, left, right):
        file_id, sheet_id = line["file_id"], line["sheet_id"]
        sw = {"source": "superworks"}
        for side, item in (("left", left), ("right", right)):
            value = item["endpoint_identity"]
            sw[side] = {"value": value, "candidate_values": [value], "port_ids": [item["record_id"]],
                        "symbol_handle": item["insert_handle"], "port_number": item["port_number"],
                        "wire_touched": True, "validation": verified.copy()}
        group = LineGroup(name, sheet_id, file_id, line["start_x"], line["start_y"],
                          line["end_x"], line["end_y"], 10., 1., [line["line_id"]])
        return Pair(name, name, sheet_id, file_id, None, left["endpoint_identity"], right["endpoint_identity"],
                    .99, "pass", "", pair_kind="wire_component_mapping",
                    evidence={"source": "superworks", "ordinary_pair_eligible": False, "superworks": sw,
                              "view_scope": {"view": "schematic", "file_id": file_id, "sheet_id": sheet_id}}), group

    def end(port, device, seq):
        return {"status": "resolved", "identity_source": "sw_port", "port_ids": [port["record_id"]],
                "file_id": port["file_id"], "port_number": port["port_number"],
                "terminal_handle": port["insert_handle"], "identity": port["endpoint_identity"],
                "device": device, "seq": seq}

    lines = [line("S2", "WIRE", 0, 0, 0, 10), line("S2", "TRUNK", 0, 0, 20, 0),
             line("S2", "TAP", 10, 0, 10, -5), line("S3", "SPAN", 20, 0, 40, 0)]
    ports = [port("S2", "SHARED", "5n321", 0, 0, "WIRE", 0), port("S2", "EXTRA", "5QD42", 0, 10, "WIRE", 1),
             port("S2", "BRANCH", "3n220", 10, -5, "TAP", 1),
             port("S3", "COMPANION", "5n321", 20, 0, "SPAN", 0),
             port("S3", "SPAN-END", "5QD41~42", 40, 0, "SPAN", 1)]
    dots = [{"file_id": "S2", "sheet_id": "S2", "handle": "JUNCTION", "x": 10., "y": 0.}]
    routes = [
        {"file_id": "S2", "sheet_id": "S2", "source_kind": "LOGGEN", "source_handle": "DECLARATION",
         "record_id": "NET", "ends_json": [end(ports[0], "5n", "321"), end(ports[1], "5QD", "42"),
                                          end(ports[2], "3n", "220")]},
        {"file_id": "S3", "sheet_id": "S3", "source_kind": "LOGGEN", "source_handle": "SPAN-DECLARATION",
         "record_id": "SPAN-NET", "wire_handle": "SPAN", "ends_json": [end(ports[3], "5n", "321"),
                       end(ports[4], "5QD", "41"), end(ports[4], "5QD", "42")]},
    ]
    extra, main_group = wire("EXTRA-WIRE", lines[0], ports[0], ports[1])
    span, span_group = wire("SPAN-WIRE", lines[3], ports[3], ports[4])
    incoming = [native_relation("I1", "5QD41", "5n321", port="41"),
                native_relation("I2", "3n220", "5n321", port="220")]
    outgoing = [native_relation(f"O{i}", "5n321", item, port="321", connection="ONE-PIN", raw="5QD41,3n220")
                for i, item in enumerate(("5QD41", "3n220"))]
    for pair in [*incoming, *outgoing]:
        pair.evidence["component_port_text_id"] = f"PIN-{pair.evidence['component_port']}"
    return lines, ports, dots, routes, [main_group, span_group], incoming, [*outgoing, extra, span], extra


@pytest.mark.parametrize(("damage", "reason", "location"), [
    (None, None, None),
    ("no_dot", "drawn_ports_disconnected", "BRANCH"),
    ("open_tap", "drawn_ports_disconnected", "BRANCH"),
    ("old_raw_sequence", "drawn_destinations_mismatch", "BRANCH"),
    ("stale_identity", "drawn_port_identity_unverified", "BRANCH"),
    ("wrong_scope", "drawn_port_identity_unverified", "BRANCH"),
    ("conflicting_range", "drawn_range_members_mismatch", "SPAN-END"),
    ("undeclared_port", "drawn_destinations_mismatch", "FOURTH"),
])
def test_schematic_net_requires_current_drawn_path_and_every_declared_destination(damage, reason, location):
    lines, ports, dots, routes, groups, incoming, outgoing, extra = _drawn_net_fixture()
    if damage == "no_dot":
        dots[0]["sheet_id"] = "S3"
    elif damage == "open_tap":
        lines[2]["start_y"] = -2
    elif damage == "old_raw_sequence":
        routes[0]["ends_json"][2]["seq"] = "229"
    elif damage == "stale_identity":
        ports[2]["validation"]["stale_suspect"] = True
    elif damage == "wrong_scope":
        routes[0]["ends_json"][2]["file_id"] = "S3"
    elif damage == "conflicting_range":
        routes[1]["ends_json"][2]["seq"] = "43"
    elif damage == "undeclared_port":
        fourth = deepcopy(ports[2])
        fourth.update(record_id="FOURTH", insert_handle="FOURTH", marker_handle="MARK-FOURTH",
                      endpoint_identity="3n221", start_x=20, end_x=20, start_y=-.5, end_y=.5,
                      wire_contacts=[{"wire_handle": "TRUNK", "wire_side": 1, "x": 20, "y": 0}])
        ports.append(fourth)
    pairs = [*incoming, *outgoing]
    facts = NativeBranchNetEvidence(lines, ports, dots, routes, groups)
    decision = facts.compare(extra, {"5QD41", "3N220"}, pairs, key=_endpoint_key, range_members=_terminal_range_members)
    assert decision["reason"] == reason
    if damage is None:
        assert decision["paths"]["BRANCH"] == [
            {"line_id": "WIRE", "junction_handle": None}, {"line_id": "TRUNK", "junction_handle": None},
            {"line_id": "TAP", "junction_handle": "JUNCTION"},
        ]
        assert [item["source_handle"] for item in decision["range_routes"]] == ["SPAN-DECLARATION"]
    else:
        assert location in [port["record_id"] for port in decision["problem_ports"]]
    issues = build_issues(pairs, groups, [], DEFAULT_CONFIG, native_branch_nets=facts)
    branch_issues = [issue for issue in issues if issue.rule_id == "R-MANY-TO-ONE" and issue.right_value == "5n321"]
    if damage is None:
        assert branch_issues == []
    else:
        [issue] = branch_issues
        assert issue.evidence["native_branch_net_failures"][0]["reason"] == reason
        assert set(issue.sheet_ids) == {"S1", decision["sheet_id"]}
        assert any(spot["sheet_id"] == decision["sheet_id"] and spot["point"]
                   for spot in issue.evidence["locations"])
