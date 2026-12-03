from __future__ import annotations

from dataclasses import replace
import json
import math

import ezdxf
import pytest

from dwg_audit.audit.superworks_extractor import (_clear_numeric_candidates_owned_by_nearer_sw_wire,
    _connect_label_stub_lines, extract_superworks_pairs)
from dwg_audit.domain.models import Pair, SheetRecord, LineGroup, LineEntity, SwConnectDot, SwConnectLabel, SwPort
from dwg_audit.extract.superworks_semantics import SuperworksData
from test_superworks_semantics import symbol,extract,text_items,xdata


def page():
    return SheetRecord("S1","F1","test.dwg",1,"1","test","二次原理图","primary","filename",True,audit_disposition="audit")


def group():
    return LineGroup("GW1","S1","F1",0,0,20,0,20,1)


def pair():
    return Pair("PW1","GW1","S1","F1",None,"323","323",.7,"review","legacy",left_text_id="same",right_text_id="same")


def run(doc,data,old=None,groups=None,mappings=None):
    return extract_superworks_pairs(data,pages=[page()],texts=text_items(doc),lines=[],line_groups=groups or [group()],pairs=old or [pair()],table_mappings=mappings or [])


def test_metadata_replaces_wrong_pair_and_preserves_old_snapshot():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    symbol(doc,"装置端子","2-1n",at=(20,0),pin_value="323")
    doc.modelspace().add_line((0,0),(20,0),dxfattribs={"layer":"CONNECT"})
    old=pair()
    result,_,ledger=run(doc,extract(doc),[old])
    new=result[0]
    assert (new.left_value,new.right_value,new.pair_kind,new.status)==("1XD2","2-1n323","wire_component_mapping","pass")
    assert new.evidence["source"]=="superworks"
    assert new.pair_id=="PW1"
    assert old.left_value=="323" and old.evidence=={}
    assert ledger[0]["category"]=="B"
    assert ledger[0]["old_pair"]["right_text_id"]=="same"


def test_partial_endpoint_keeps_legacy_values():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    doc.modelspace().add_line((0,0),(20,0))
    old=pair()
    result,_,_=run(doc,extract(doc),[old])
    assert (result[0].left_value,result[0].right_value,result[0].status)==(old.left_value,old.right_value,old.status)
    assert result[0].evidence["superworks"]["partial"]


def test_uncovered_result_is_unchanged():
    doc=ezdxf.new()
    old=pair()
    result,_,ledger=run(doc,SuperworksData(),[old])
    assert result==[old] and result[0] is old and ledger==[]


def test_dangling_reference_is_review_and_auditable():
    doc=ezdxf.new()
    insert,_=symbol(doc,"端子","1XD2")
    symbol(doc,"装置端子","2-1n",at=(20,0),pin_value="323")
    xdata(insert,"LD_SYMB2_LABEL",[(1005,"FFFF")])
    result,_,ledger=run(doc,extract(doc))
    assert result[0].status=="review"
    assert "dangling_label_handle" in result[0].evidence["sw_conflicts"]
    assert ledger[0]["category"]=="D"
    from dwg_audit.audit.rules import build_issues
    issues=build_issues(result,[group()],[page()],{"rules":{"enable":[]}})
    assert next(i for i in issues if i.rule_id=="R-SUPERWORKS-CONFLICT").title=="SuperWORKS 元数据关联冲突"


def test_physical_competition_is_review_separated_same_names_are_allowed():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    symbol(doc,"端子","1XD2",at=(0,40))
    symbol(doc,"端子","TD10",at=(20,0))
    doc.modelspace().add_line((0,0),(20,0))
    result,_,_=run(doc,extract(doc))
    assert result[0].status=="pass"
    symbol(doc,"端子","TD11",at=(0,0))
    result,_,_=run(doc,extract(doc))
    assert result[0].status=="review"
    assert "competing_physical_port_identities" in result[0].evidence["sw_conflicts"]
    from dwg_audit.audit.rules import build_issues
    issue = next(i for i in build_issues(result, [group()], [page()], {"rules": {"enable": []}})
                 if i.rule_id == "R-SUPERWORKS-CONFLICT")
    assert "互指编号为 1XD2" in issue.summary and "互指编号为 TD11" in issue.summary
    assert "未绑定" not in issue.summary


def test_overlapping_terminal_blocks_describe_only_their_bound_label_evidence(tmp_path):
    from dataclasses import asdict

    from dwg_audit.audit.rules import build_issues
    from dwg_audit.desktop.state_store import DesktopStateStore

    doc = ezdxf.new()
    known, _ = symbol(doc, "端子", "1QD2")
    other, _ = symbol(doc, "端子", "1QD3", at=(0.000001, 0))
    other.discard_xdata("LD_SYMB2_LABEL")
    symbol(doc, "端子", "1QD1", at=(20, 0))
    doc.modelspace().add_line((0, 0), (20, 0))
    result, _, _ = run(doc, extract(doc))
    issues = build_issues(result, [group()], [page()], {"rules": {"enable": []}})
    issue = next(i for i in issues if i.rule_id == "R-SUPERWORKS-CONFLICT")

    assert issue.severity == "review"
    assert issue.primary_pair_id == result[0].pair_id
    assert issue.title == "端子块在该接点重叠，端子编号归属待确认"
    assert f"/{known.dxf.handle} 的互指编号为 1QD2" in issue.summary
    assert f"/{other.dxf.handle} 的编号标签未绑定" in issue.summary
    assert "1QD3" not in issue.explanation
    assert "删除" not in issue.recommended_action

    old_issue = asdict(issue)
    old_issue.update(title="SuperWORKS 元数据关联冲突", summary="metadata conflict",
                     explanation="旧说明", recommended_action=None)
    store = DesktopStateStore(tmp_path / "state.sqlite")
    store.replace_issue_summaries("old-run", [old_issue])
    restored = store.load_issue_summary("old-run", issue.issue_id)
    assert restored is not None
    for field in ("title", "summary", "explanation", "recommended_action", "severity", "primary_pair_id",
                  "related_pair_ids", "evidence_refs"):
        assert restored[field] == getattr(issue, field)
    assert restored["locations"] == issue.evidence["locations"]


def test_dictionary_unknown_does_not_demote_pair():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    symbol(doc,"端子","TD10",at=(20,0))
    doc.modelspace().add_line((0,0),(20,0))
    data=extract(doc)
    data.dictionary={"names":["something_else"]}
    result,_,_=run(doc,data)
    assert result[0].status=="pass"
    assert result[0].evidence["sw_dictionary_warnings"]["effect"]=="warning_only"


def test_strip_parallel_branches_are_separate_production_mappings():
    from dwg_audit.domain.models import SwStripRow
    row=SwStripRow("ROW","S1","F1",row_handle="A",endpoint_identity="1XD2",
        header={"handle":"B","normalized":"1XD","text_id":"TH"},row={"handle":"A","normalized":"2","text_id":"TR"},
        connections=[{"value":v,"normalized":v,"handle":h,"text_id":"T"+h,"side":"left","branch":branch} for v,h,branch in [("2-1n323","C","_1"),("1DK-3","D","_2")]])
    data=SuperworksData(strip_rows=[row])
    old=replace(pair(),pair_kind="table_mapping",left_text_id="TR",right_text_id="TC",evidence={"table_mapping":{"middle_text_id":"TR","header_text_id":"TH"}})
    result,mappings,ledger=run(ezdxf.new(),data,[old])
    assert len(result)==2 and {p.right_value for p in result}=={"2-1n323","1DK-3"}
    assert all(p.status=="pass" for p in result)
    assert len(mappings[0]["mappings"])==2
    assert len(ledger[0]["new_pairs"])==2
    from dwg_audit.audit.rules import _high_confidence_source_eligible
    assert all(_high_confidence_source_eligible(p) for p in result)
    assert {(p.evidence["superworks"]["side"],p.evidence["superworks"]["branch"]) for p in result}=={("left","_1"),("left","_2")}
    from dwg_audit.domain.models import Pair
    from dwg_audit.audit.rules import build_issues
    from dwg_audit.utils.config import load_config
    ordinary=Pair("PSW-WIRE","GW1","S1","F1",None,"1XD2","2-1n323",.99,"pass","verified",
        confidence_bucket="high",pair_kind="ordinary_pair",evidence={"source":"superworks","ordinary_pair_eligible":True,
            "superworks":{"source":"superworks","left":{"value":"1XD2","category":"端子","port_ids":["P1"],"wire_touched":True},
                "right":{"value":"2-1n323","category":"装置端子","port_ids":["P2"],"wire_touched":True}}})
    issues=build_issues([*result,ordinary],[],[page()],load_config(None))
    assert not any(issue.rule_id=="R-TABLE-MAPPING-SOURCE-CONFLICT" for issue in issues)
    assert not any(issue.rule_id=="R-DUPLICATE-PAIR" for issue in issues)


def test_same_strip_terminal_link_uses_bridge_mapping_and_leaves_ordinary_index():
    from dwg_audit.domain.models import SwStripRow
    doc=ezdxf.new()
    symbol(doc,"端子","1ID1")
    symbol(doc,"端子","1ID2",at=(20,0))
    doc.modelspace().add_line((0,0),(20,0),dxfattribs={"layer":"CONNECT"})
    data=extract(doc)
    header={"handle":"H1","text_id":"TH1","normalized":"1ID","resolved":True}
    data.strip_rows=[SwStripRow("R1","S1","F1",row_handle="R1",header=header,row={"text_id":"TR1","normalized":"1"},endpoint_identity="1ID1",validation={"reciprocal_ok":True}),
        SwStripRow("R2","S1","F1",row_handle="R2",header=header,row={"text_id":"TR2","normalized":"2"},endpoint_identity="1ID2",validation={"reciprocal_ok":True})]
    output,_,_=run(doc,data)
    new=next(p for p in output if p.evidence.get("source")=="superworks")
    assert (new.pair_kind,new.status)==("bridge_mapping","pass")
    assert new.evidence["ordinary_pair_eligible"] is False
    assert new.evidence["bridge_mapping_kind"]=="superworks_terminal_strip_same_header"
    from dwg_audit.audit.rules import _ordinary_pair_eligible
    assert not _ordinary_pair_eligible(new)
    data.strip_rows[1].header={"handle":"H2","text_id":"TH2","normalized":"1ID","resolved":True}
    output,_,_=run(doc,data)
    cross_strip=next(p for p in output if p.evidence.get("source")=="superworks")
    assert cross_strip.pair_kind=="ordinary_pair" and cross_strip.status=="pass"


def test_unpaired_metadata_wire_is_coverage_only_without_production_pair():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    entity=doc.modelspace().add_line((0,0),(20,0),dxfattribs={"layer":"CONNECT"})
    line=LineEntity("L1","S1","F1",entity.dxf.handle,"LINE","CONNECT",0,0,20,0,20,0,0,0,20,0)
    data=extract(doc)
    groups=[]
    output,_,ledger=extract_superworks_pairs(data,pages=[page()],texts=text_items(doc),lines=[line],
        line_groups=groups,pairs=[],table_mappings=[])
    assert output==[] and ledger==[]
    assert len(groups)==1 and groups[0].line_group_id.startswith("GWSW")
    assert any(item["line_group_origin"]=="metadata_wire_reference" and item["identity_resolved"]
        for item in data.coverage_observations)


def test_network_multi_endpoint_retains_all_alternatives_without_selecting_one():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    symbol(doc,"端子","TD10",at=(20,0))
    symbol(doc,"端子","TD11",at=(5,20))
    raw=[]
    for index,(a,b) in enumerate([((0,0),(5,0)),((5,0),(20,0)),((5,0),(5,20))]):
        e=doc.modelspace().add_line(a,b,dxfattribs={"layer":"CONNECT"})
        raw.append(LineEntity(f"L{index}","S1","F1",e.dxf.handle,"LINE","CONNECT",*a,*b,
            length=math.hypot(b[0]-a[0],b[1]-a[1]),angle_deg=0,bbox_min_x=min(a[0],b[0]),bbox_min_y=min(a[1],b[1]),bbox_max_x=max(a[0],b[0]),bbox_max_y=max(a[1],b[1])))
    g=replace(group(),end_x=5,length=5,member_line_ids=["L0"])
    output,_,_=extract_superworks_pairs(extract(doc),pages=[page()],texts=text_items(doc),lines=raw,line_groups=[g],pairs=[pair()],table_mappings=[])
    original=next(p for p in output if p.line_group_id=="GW1")
    assert original.status=="review"
    assert original.right_value==pair().right_value
    assert original.evidence["superworks"]["right"]["candidate_values"]==["TD10","TD11"]


def test_metadata_touched_wire_omitted_by_legacy_gets_stable_reference():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    symbol(doc,"装置端子","2-1n",at=(20,0),pin_value="323")
    e=doc.modelspace().add_line((0,0),(20,0),dxfattribs={"layer":"CONNECT"})
    line=LineEntity("L1","S1","F1",e.dxf.handle,"LINE","CONNECT",0,0,20,0,20,0,0,0,20,0)
    groups=[]
    result,_,ledger=extract_superworks_pairs(extract(doc),pages=[page()],texts=text_items(doc),lines=[line],line_groups=groups,pairs=[],table_mappings=[])
    assert len(groups)==1 and groups[0].member_line_ids==["L1"]
    assert result[0].status=="pass" and result[0].left_value=="1XD2" and result[0].right_value=="2-1n323"
    assert ledger[0]["old_pair"] is None and ledger[0]["category"]=="A"


def _run_folded_wire(*, middle_layer="0", middle_offset=0.0, artwork=False, crossing=False,
                     branch=False, competing_port=False, wrong_wire_contact=False):
    doc = ezdxf.new()
    left, label = symbol(doc, "装置端子", "1n", pin_value="531")
    right, _ = symbol(doc, "装置端子", "1n", at=(12, 9), pin_value="532")
    xdata(right, "LD_SYMB2_LABEL", [(1005, label.dxf.handle)])
    xdata(label, "LD_SYMB2_LABEL", [(1005, left.dxf.handle), (1005, right.dxf.handle)])
    if competing_port:
        symbol(doc, "端子", "1XD2", at=(12, 9))
    geometry = [((0, 0), (4, 0)), ((4 + middle_offset, 0), (4 + middle_offset, 5)),
                ((4, 5), (12, 5)), ((12, 5), (12, 9))]
    if crossing:
        geometry[1] = ((4 + middle_offset, -1), (4 + middle_offset, 6))
    if branch:
        geometry.append(((4, 3), (7, 3)))
    entities = [doc.modelspace().add_line(a, b, dxfattribs={"layer": middle_layer if i == 1 else "0"})
                for i, (a, b) in enumerate(geometry)]
    lines = [replace(_line_entity(f"L{i}", e.dxf.handle, a, b), layer=e.dxf.layer,
                     source_block_name="frame" if artwork and i == 1 else None)
             for i, (e, (a, b)) in enumerate(zip(entities, geometry))]
    data = extract(doc)
    if wrong_wire_contact:
        data.ports[1].wire_contacts[0]["wire_handle"] = "FFFF"
    groups = []
    output, _, _ = extract_superworks_pairs(data, pages=[page()], texts=text_items(doc), lines=lines,
                                            line_groups=groups, pairs=[], table_mappings=[])
    return output, groups, data, lines


@pytest.mark.parametrize("offset", [0.0, 0.02])
def test_folded_wire_uses_ungrouped_segments_and_one_native_claim(offset):
    from dwg_audit.audit.native_branches import _is_schematic_plugin_continuation

    pairs, groups, data, lines = _run_folded_wire(middle_offset=offset)
    assert len(pairs) == 1
    native = pairs[0]
    assert (native.left_value, native.right_value, native.status) == ("1n531", "1n532", "pass")
    assert _is_schematic_plugin_continuation(native, native.evidence)
    evidence = native.evidence["superworks"]["wire_path"]
    assert [segment["handle"] for segment in evidence["segments"]] == [line.handle for line in lines]
    assert [junction["gap"] for junction in evidence["junctions"]] == pytest.approx([offset, offset, 0])
    assert evidence["start_contact"]["wire_handle"] == lines[0].handle
    assert evidence["end_contact"]["wire_handle"] == lines[-1].handle
    assert next(g for g in groups if g.line_group_id == native.line_group_id).member_line_ids == [line.line_id for line in lines]
    assert sorted(item["state"] for item in data.resolution_observations) == ["EXCLUDED", "EXCLUDED", "RESOLVED"]


@pytest.mark.parametrize("options", [
    {"middle_offset": 0.15},
    {"middle_layer": "BORDER"},
    {"artwork": True},
    {"crossing": True},
    {"branch": True},
    {"competing_port": True},
    {"wrong_wire_contact": True},
])
def test_folded_wire_rejects_unverified_paths(options):
    pairs, _, _, _ = _run_folded_wire(**options)
    assert not any("wire_path" in pair.evidence.get("superworks", {}) for pair in pairs)
    assert not any({pair.left_value, pair.right_value} == {"1n531", "1n532"} for pair in pairs)


@pytest.mark.parametrize(("split_edge", "mixed_layers"), [(False, False), (True, False), (True, True)])
def test_custom_frame_contact_references_do_not_complete_each_other(split_edge, mixed_layers):
    doc = ezdxf.new()
    symbol(doc, "端子", "1XD2", at=(0, 0))
    symbol(doc, "端子", "TD10", at=(0, 10))
    outline = [((0, 10), (4, 10)), ((4, 10), (4, 0)), ((4, 0), (0, 0))]
    contact_edges = [((0, 0), (0, 5)), ((0, 5), (0, 10))] if split_edge else [((0, 0), (0, 10))]
    lines = []
    for index, (start, end) in enumerate(outline + contact_edges):
        layer = "CONNECT" if mixed_layers and index == len(outline) else "CUSTOM"
        entity = doc.modelspace().add_line(start, end, dxfattribs={"layer": layer})
        lines.append(replace(_line_entity(f"L{index}", entity.dxf.handle, start, end),
                             layer=layer, dxf_visible=True))
    data = extract(doc)
    groups = []
    output, _, _ = extract_superworks_pairs(data, pages=[page()], texts=text_items(doc), lines=lines,
                                            line_groups=groups, pairs=[], table_mappings=[])
    assert output == []
    observed = {handle for observation in data.resolution_observations
                if observation["reason_codes"] == ["custom_layer_requires_wire_proof"]
                for handle in observation["source_handles"]}
    assert {line.handle for line in lines[len(outline):] if line.layer == "CUSTOM"} <= observed


def test_custom_line_referenced_by_its_native_wire_record_is_admitted():
    from dwg_audit.extract.superworks_loggen import read_page_wire_routes
    from test_superworks_wire_route_admission import _loggen

    doc = ezdxf.new()
    left, _ = symbol(doc, "端子", "1XD2", at=(0, 0))
    right, _ = symbol(doc, "端子", "TD10", at=(20, 0))
    wire = doc.modelspace().add_line((0, 0), (20, 0), dxfattribs={"layer": "CUSTOM"})
    _loggen(doc, wire.dxf.handle, [(left.dxf.handle, "1", "端子"), (right.dxf.handle, "1", "端子")])
    line = replace(_line_entity("L1", wire.dxf.handle, (0, 0), (20, 0)), layer="CUSTOM", dxf_visible=True)
    data = extract(doc)
    data.wire_route_pages.append(read_page_wire_routes(doc, file_id="F1", sheet_id="S1"))
    output, _, _ = extract_superworks_pairs(data, pages=[page()], texts=text_items(doc), lines=[line],
                                            line_groups=[], pairs=[], table_mappings=[],
                                            wire_route_sheet_numbers={"F1": "1"})
    native, = output
    assert (native.left_value, native.right_value, native.status) == ("1XD2", "TD10", "pass")
    assert native.evidence["sw_wire_route"]["wire_confirmed"]


@pytest.mark.parametrize("scenario", [
    "verified", "mixed_layers", "untagged_segment", "empty_style", "unknown_style",
    "wrong_anchor_handle", "wrong_anchor_pin", "ambiguous_terminal", "closed_frame",
    "hidden_layer", "frozen_layer", "hidden_entity", "frame_layer", "open_gap", "interior_branch",
])
def test_folded_wire_requires_independent_style_evidence_for_each_custom_segment(scenario):
    import re

    from dwg_audit.extract.cad_extract import _extract_graphic_entity, _layer_visibility_by_name
    from dwg_audit.extract.superworks_loggen import read_page_wire_routes
    from dwg_audit.utils.ids import IdFactory
    from test_superworks_wire_route_admission import _loggen

    doc = ezdxf.new()
    for layer in ("CUSTOM", "CUSTOM_2", "BORDER"):
        doc.layers.new(layer)
    symbol(doc, "端子", "1XD2", at=(0, 0))
    symbol(doc, "端子", "1XD3", at=(12, 9))
    if scenario == "ambiguous_terminal":
        symbol(doc, "端子", "1XD3", at=(12, 9))
    anchor_left, _ = symbol(doc, "端子", "TD10", at=(30, 20))
    anchor_right, _ = symbol(doc, "端子", "TD11", at=(40, 20))
    model = doc.modelspace()
    style = "电流回路线:*"
    anchor = model.add_line((30, 20), (40, 20))
    xdata(anchor, "LD_LINE_STYLE", [(1000, style)])
    reference = anchor
    if scenario == "wrong_anchor_handle":
        reference = model.add_line((30, 30), (40, 30))
        xdata(reference, "LD_LINE_STYLE", [(1000, style)])
    record = _loggen(doc, reference.dxf.handle, [
        (anchor_left.dxf.handle, "1", "端子"),
        (anchor_right.dxf.handle, "2" if scenario == "wrong_anchor_pin" else "1", "端子"),
    ])
    points = [(0, 0), (4, 0), (4, 5), (12, 5), (12, 9)]
    wires = []
    for index, (start, end) in enumerate(zip(points, points[1:])):
        layer = "CUSTOM_2" if index == 1 else "CUSTOM"
        if index == 1 and scenario == "frame_layer":
            layer = "BORDER"
        if index == 1 and scenario == "open_gap":
            start, end = (4.15, 0), (4.15, 5)
        wire = model.add_line(start, end, dxfattribs={"layer": layer})
        value = style
        if index == 1 and scenario in {"empty_style", "unknown_style"}:
            value = "" if scenario == "empty_style" else "Decoration"
        if index != 1 or scenario != "untagged_segment":
            xdata(wire, "LD_LINE_STYLE", [(1000, value)])
        wires.append(wire)
    if scenario == "hidden_layer":
        doc.layers.get("CUSTOM_2").off()
    if scenario == "frozen_layer":
        doc.layers.get("CUSTOM_2").freeze()
    if scenario == "hidden_entity":
        wires[1].dxf.invisible = 1
    if scenario == "closed_frame":
        for start, end in zip([(0, 0), (-4, 0), (-4, 9)], [(-4, 0), (-4, 9), (12, 9)]):
            model.add_line(start, end, dxfattribs={"layer": "CUSTOM"})
    if scenario == "interior_branch":
        model.add_line((4, 3), (7, 3), dxfattribs={"layer": "CUSTOM"})
    if scenario == "verified":
        wires[1].dxf.layer = "CUSTOM"
        model.add_line((1, 7), (5, 7), dxfattribs={"layer": "CUSTOM"})

    lines = []
    line_ids = IdFactory("L")
    visibility = _layer_visibility_by_name(doc)
    for entity in model.query("LINE"):
        _extract_graphic_entity(entity, sheet=page(), numeric_pattern=re.compile(r"\d+"),
            text_ids=IdFactory("T"), line_ids=line_ids, block_ids=IdFactory("B"), polyline_ids=IdFactory("P"),
            sheet_texts=[], sheet_lines=lines, sheet_blocks=[], sheet_polylines=[], layer_visibility_by_name=visibility)
    data = extract(doc)
    data.wire_route_pages.append(read_page_wire_routes(doc, file_id="F1", sheet_id="S1"))
    groups = []
    if scenario == "untagged_segment":
        untagged = next(line for line in lines if line.handle == wires[1].dxf.handle)
        groups.append(LineGroup("GL", "S1", "F1", 4, 0, 4, 5, 5, 1.0, [untagged.line_id], ["CUSTOM_2"], "vertical"))
    pairs, _, _ = extract_superworks_pairs(data, pages=[page()], texts=text_items(doc), lines=lines,
                                            line_groups=groups, pairs=[], table_mappings=[], native_only=True)
    recovered = [pair for pair in pairs if pair.evidence.get("superworks", {}).get("wire_path")]
    if scenario not in {"verified", "mixed_layers"}:
        assert recovered == []
        assert not any({pair.left_value, pair.right_value} == {"1XD2", "1XD3"} for pair in pairs)
        return
    native, = recovered
    assert (native.left_value, native.right_value, native.status) == ("1XD2", "1XD3", "pass")
    segments = native.evidence["superworks"]["wire_path"]["segments"]
    assert [segment["handle"] for segment in segments] == [wire.dxf.handle for wire in wires]
    assert all(segment["wire_style_evidence"] == {
        "style": style, "anchor_line_handle": anchor.dxf.handle, "loggen_record_handle": record.dxf.handle,
    } for segment in segments)


def test_port_without_real_wire_cannot_promote_legacy_pair():
    doc=ezdxf.new()
    symbol(doc,"端子","1XD2")
    symbol(doc,"端子","TD10",at=(20,0))
    result,_,_=run(doc,extract(doc))
    assert result[0].status=="review"
    assert "port_not_touched_by_wire" in result[0].evidence["superworks"]["left"]["reason_codes"]
    assert not result[0].evidence.get("sw_conflicts")


def test_conflicted_strip_pair_cannot_become_high_confidence_audit_fact():
    from dwg_audit.audit.rules import _high_confidence_source_eligible
    conflict=replace(pair(),pair_kind="table_mapping",status="review",evidence={"source":"superworks","sw_conflicts":["invalid_strip_header_reference"]})
    assert _high_confidence_source_eligible(conflict) is False


def _line_entity(line_id, handle, start, end, *, source_block_name=None):
    length = math.dist(start, end)
    return LineEntity(line_id=line_id, sheet_id="S1", file_id="F1", handle=handle,
        source_entity_type="LINE", layer="0", start_x=start[0], start_y=start[1],
        end_x=end[0], end_y=end[1], length=length, angle_deg=0.0,
        bbox_min_x=min(start[0], end[0]), bbox_min_y=min(start[1], end[1]),
        bbox_max_x=max(start[0], end[0]), bbox_max_y=max(start[1], end[1]),
        source_block_name=source_block_name)


def _numeric_pin_pair():
    evidence = {"source": "wire_component_mapping", "pair_key": "5QD3->13",
        "selected_pair_candidate_id": "PC1", "selected_right_candidate_id": "C13",
        "selected_right_text_id": "T13", "selected_right_raw_text": "13",
        "selected_right_channel": "terminal_numeric_channel", "numeric_endpoint": "13",
        "numeric_endpoint_text_id": "T13", "numeric_endpoint_raw": "13", "selected_score": 0.8,
        "score_breakdown": {"left_score": 1.0, "right_score": 0.8},
        "superworks": {"left": {"value": "5QD3", "category": "端子", "wire_touched": True},
            "right": {"value": None, "endpoint_identity": None, "category": "内部元件", "wire_touched": True,
                "ports": [{"start": [0.0, -0.5], "end": [0.0, 0.5]}]}}}
    return Pair("P1", "G1", "S1", "F1", "PC1", "5QD3", "13", 0.8, "review", "low confidence",
        evidence=evidence, right_candidate_id="C13", left_text_id="TQD", right_text_id="T13",
        left_coord_x=0.5, left_coord_y=0.0, right_coord_x=9.0, right_coord_y=0.0,
        left_score=1.0, right_score=0.8, pair_key="5QD3->13", pair_kind="wire_component_mapping")


def _ownership_fixture(slot_text="13", add_second_owner=False, unregistered_route_end=False):
    pair = _numeric_pin_pair()
    own_line = _line_entity("OWN_L", "OWN", (0.0, 0.0), (1.0, 0.0))
    foreign_line = _line_entity("FOREIGN_L", "FOREIGN", (10.0, 0.0), (12.0, 0.0))
    lines = [own_line, foreign_line]
    groups = [LineGroup("G1", "S1", "F1", 0.0, 0.0, 1.0, 0.0, 1.0, 1.0, ["OWN_L"]),
        LineGroup("G2", "S1", "F1", 10.0, 0.0, 12.0, 0.0, 2.0, 1.0, ["FOREIGN_L"])]
    wire = SwPort("FP", "S1", "F1", category="端子", start_x=10.0, start_y=0.0,
        end_x=10.5, end_y=0.0, wire_contacts=[{"wire_handle": "FOREIGN"}])
    ends = [{"status": "resolved_by_symb2_text", "identity_source": "symb2_text_slot",
        "identity": f"5YFA-{slot_text}", "port_ids": [] if unregistered_route_end else ["FP"],
        "terminal_handle": "TERM", "port_number": "1",
        "symb2": {"slot_text": slot_text}}, {"status": "resolved", "identity_source": "sw_port",
        "identity": "5QD3", "port_ids": ["FP"]}]
    routes = [{"record_id": "ROUTE1", "file_id": "F1", "sheet_id": "S1", "wire_handle": "FOREIGN",
        "both_ends_resolved": True, "ends_json": json.dumps(ends), "admission_status": "consumed_unchecked"}]
    if add_second_owner:
        second_line = _line_entity("FOREIGN2_L", "FOREIGN2", (8.0, 0.0), (7.0, 0.0))
        lines.append(second_line)
        groups.append(LineGroup("G3", "S1", "F1", 8.0, 0.0, 7.0, 0.0, 1.0, 1.0, ["FOREIGN2_L"]))
        second_wire = SwPort("FP2", "S1", "F1", category="端子", start_x=8.0, start_y=0.0,
            end_x=8.5, end_y=0.0, wire_contacts=[{"wire_handle": "FOREIGN2"}])
        wire2_ends = [{"status": "resolved_by_symb2_text", "identity_source": "symb2_text_slot",
            "identity": f"1FA-{slot_text}", "port_ids": ["FP2"], "symb2": {"slot_text": slot_text}},
            {"status": "resolved", "identity_source": "sw_port", "identity": "1QD3", "port_ids": ["FP2"]}]
        routes.append({"record_id": "ROUTE2", "file_id": "F1", "sheet_id": "S1", "wire_handle": "FOREIGN2",
            "both_ends_resolved": True, "ends_json": json.dumps(wire2_ends), "admission_status": "consumed_unchecked"})
        return pair, groups, lines, SuperworksData(ports=[wire, second_wire], wire_route_rows=routes)
    data = SuperworksData(ports=[wire], wire_route_rows=routes)
    if unregistered_route_end:
        data.unregistered_symb2 = [{"file_id": "F1", "sheet_id": "S1", "insert_handle": "TERM",
            "termpoints": [{"number": "1", "a": (10.0, -0.5), "b": (10.5, 0.5)}]}]
    return pair, groups, lines, data


def test_nearer_resolved_sw_wire_rejects_only_the_unowned_numeric_pin_candidate():
    pair, groups, lines, data = _ownership_fixture()
    output = [pair]
    changed = _clear_numeric_candidates_owned_by_nearer_sw_wire(output, data, groups, lines, [])
    assert changed == 1
    result = output[0]
    assert (result.status, result.left_value, result.right_value) == ("review", "5QD3", None)
    assert result.right_candidate_id is None and result.right_text_id is None
    assert result.selected_pair_candidate_id is None
    assert result.pair_key == "5QD3->?"
    assert result.evidence["numeric_endpoint"] is None
    assert result.evidence["rejected_numeric_candidate"]["route_witnesses"][0]["identity"] == "5YFA-13"
    assert "端点为无编号元件引脚" in result.rationale


def test_nearer_wire_filter_requires_matching_slot_and_unambiguous_owner():
    pair, groups, lines, data = _ownership_fixture(slot_text="14")
    output = [pair]
    assert _clear_numeric_candidates_owned_by_nearer_sw_wire(output, data, groups, lines, []) == 0
    assert output[0] is pair and output[0].right_value == "13"

    pair, groups, lines, data = _ownership_fixture(add_second_owner=True)
    output = [pair]
    assert _clear_numeric_candidates_owned_by_nearer_sw_wire(output, data, groups, lines, []) == 0
    assert output[0] is pair and output[0].right_value == "13"


def test_nearer_wire_filter_uses_unregistered_symb2_termpoint_without_port_ids():
    pair, groups, lines, data = _ownership_fixture(unregistered_route_end=True)
    output = [pair]
    assert _clear_numeric_candidates_owned_by_nearer_sw_wire(output, data, groups, lines, []) == 1
    witness = output[0].evidence["rejected_numeric_candidate"]["route_witnesses"][0]
    assert witness["identity"] == "5YFA-13"
    assert witness["terminal_handle"] == "TERM"
    assert witness["distance_to_foreign_endpoint"] <= 0.6


def test_connect_label_stub_pair_uses_short_symbol_lines_and_ignores_long_frame_edge():
    label = SwConnectLabel("C1", "S1", "F1", text={"anchor_x": 393.0, "anchor_y": 153.0})
    lines = [
        _line_entity("STUB1", "S1", (390.5, 153.0), (392.0, 153.0), source_block_name="symbol"),
        _line_entity("STUB2", "S2", (390.0, 153.5), (392.5, 153.5), source_block_name="symbol"),
        _line_entity("DUPLICATE", "S3", (390.0, 153.5), (392.5, 153.5), source_block_name="symbol"),
        _line_entity("FRAME", "FRAME", (370.0, 152.5), (390.0, 152.5), source_block_name="table"),
    ]
    support = _connect_label_stub_lines(label, (390.0, 152.5), lines)
    assert {line.line_id for line in support} == {"STUB1", "STUB2", "DUPLICATE"}
    assert "FRAME" not in {line.line_id for line in support}


def test_two_unverified_metadata_destinations_keep_legacy_pair_and_unique_ids():
    from dwg_audit.domain.models import SwPartInstance,SwConnectLabel
    part=SwPartInstance("PART","S1","F1",insert_handle="A",label={"handle":"B","text_id":"TB"})
    connections=[SwConnectLabel(f"C{n}","S1","F1",text={"handle":f"H{n}","text_id":"DEST","value":value},
                    part_id="PART",port_number=str(n),endpoint_identity=f"1DK-{n}") for n,value in [(1,"ZD1"),(2,"ZD2")]]
    old=replace(pair(),pair_kind="component_mapping",right_text_id="DEST")
    output,_,ledger=run(ezdxf.new(),SuperworksData(part_instances=[part],connect_labels=connections),[old])
    assert len(output)==3 and len({p.pair_id for p in output})==3
    assert old in output
    assert {p.left_value for p in output if p is not old}=={"1DK-1","1DK-2"}
    assert not any(entry.get("old_pair") and entry["old_pair"]["pair_id"] == old.pair_id for entry in ledger)
