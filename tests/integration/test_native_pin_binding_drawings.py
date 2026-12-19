"""Optional replay of actual SuperWORKS blocks and one-sheet edits on DXF copies."""

from copy import deepcopy
import json
import logging
from pathlib import Path

import ezdxf
import pyarrow.parquet as pq
import pytest

from dwg_audit import pipeline
from dwg_audit.audit.native_pin_binding import NativePinIndex
from dwg_audit.candidate_decision import finalize
from dwg_audit.extract.superworks_semantics import extract_superworks_semantics
from dwg_audit.ingest.dwg_converter import _detect_odafc_exe, convert_source_files
from dwg_audit.ingest.project_scanner import scan_project
from dwg_audit.report import rerun_audit_from_findings
from dwg_audit.report.physical_coverage import read_physical_coverage
from dwg_audit.utils.config import DEFAULT_CONFIG


@pytest.fixture(scope="module")
def drawings(tmp_path_factory):
    root = Path(__file__).resolve().parents[2] / "test"
    config = deepcopy(DEFAULT_CONFIG)
    config["runtime"]["profile"] = "production"
    project = next(root.glob("【出原理图】*/23000 *"), None)
    if not project or _detect_odafc_exe(config) is None:
        pytest.skip("Requires the optional local protection cabinet drawings and ODA")
    scan = scan_project(project, config=config)
    files = [s for s in scan.manifest.source_files if s.filename.startswith(("10 ", "23 ", "27 "))]
    if len(files) != 3:
        pytest.skip("The three original views are unavailable")
    scan.manifest.source_files = files
    scan.pages = [p for p in scan.pages if p.file_id in {s.file_id for s in files}]
    scan.manifest.valid_dwg_files = scan.manifest.file_count = scan.manifest.sheet_count = len(files)
    convert_source_files(files, tmp_path_factory.mktemp("pin-pages"), config, logging.getLogger("test"))
    assert all(s.conversion_status == "converted" for s in files)
    return project, scan, config


def _edit(scan, change, tmp_path):
    target = "27 " if change == "destination" else "23 " if change == "row_destination" else "10 "
    source = next(s for s in scan.manifest.source_files if s.filename.startswith(target))
    doc = ezdxf.readfile(source.dxf_path)
    if change == "destination":
        text = doc.entitydb["16358"]
        assert text.dxf.text == "1n219"
        text.dxf.text = "1n231"
    elif change == "row_destination":
        text = doc.entitydb["24279"]
        assert text.dxf.text == "1n216,ZJ1-8"
        text.dxf.text = "1n216,ZJ7-8"
    elif change == "pin_text":
        assert doc.entitydb["200D1"].dxf.text == "8"
        doc.entitydb["200D1"].dxf.text = "9"
    elif change == "cut":
        wire = doc.entitydb["200DA"]
        wire.dxf.end = wire.dxf.end - (0, .02, 0)
    elif change in {"remove_dot", "hide_dot", "elevate_dot"}:
        for handle in ("200DB", "200DC"):
            dot = doc.entitydb[handle]
            if change == "hide_dot":
                dot.dxf.invisible = 1
            elif change == "elevate_dot":
                dot.dxf.elevation = 10
            else:
                doc.modelspace().delete_entity(dot)
    else:
        raise AssertionError(change)
    source.dxf_path = str(tmp_path / (change + ".dxf"))
    doc.saveas(source.dxf_path)


@pytest.mark.parametrize("change", ["original", "cut", "remove_dot", "hide_dot", "elevate_dot", "pin_text",
                                    "destination", "row_destination", "stored_device", "stored_component",
                                    "stored_text_identity", "stored_slot_text"])
def test_native_multi_end_uses_drawn_junction_and_independent_views(drawings, tmp_path, monkeypatch, change):
    project, original, config = drawings
    scan = deepcopy(original)
    if change != "original" and not change.startswith("stored_"):
        _edit(scan, change, tmp_path)
    # Only isolate the DWG import. Use production extraction, merging, persistence and re-audit.
    monkeypatch.setattr(pipeline, "scan_project", lambda *a, **kw: scan)
    monkeypatch.setattr(pipeline, "convert_source_files", lambda *a, **kw: [])
    out, = pipeline.analyze_input_root(project, tmp_path, config, logging.getLogger("test"))
    if change.startswith("stored_"):
        # Make one saved declaration disagree with the old proof. The new
        # re-audit must notice it without opening the source drawing again.
        import pyarrow as pa
        path = out / "findings/sw_wire_routes.parquet"
        table = pq.read_table(path)
        rows = table.to_pylist()
        route, = [r for r in rows if r["source_handle"] == "21E8D" and r["file_id"] == "F0010"]
        ends = json.loads(route["ends_json"])
        if change == "stored_device":
            assert ends[0]["seq"] == "216"
            ends[0]["seq"] = "999"
        elif change == "stored_component":
            assert ends[2]["seq"] == "8"
            ends[2]["seq"] = "9"
        elif change == "stored_slot_text":
            ends[2]["symb2"]["slot_text"] = "9"
        else:
            ends[2]["symb2"]["identity"] = "ZJ1-9"
        route["ends_json"] = json.dumps(ends, ensure_ascii=False)
        pq.write_table(pa.Table.from_pylist(rows, schema=table.schema), path)
    audit = rerun_audit_from_findings(out, config)
    issues = json.loads((audit / "issues.json").read_text(encoding="utf-8"))
    traces = [json.loads(row["component_net_json"])
              for row in pq.read_table(out / "findings/sw_wire_routes.parquet").to_pylist()
              if row.get("component_net_json")]
    trace, = [r for r in traces if r["insert_handle"] == "200CE"]
    assert trace["local_number"] == "2" and trace["electrical_union_eligible"] is False
    assert all(r["reason"] is None for r in traces if r != trace)
    branches = [i for i in issues if i["rule_id"] == "R-CROSS-PAGE-CONFLICT"]
    rows = read_physical_coverage(out / "findings", kind="port", status="candidate", reference="200CE")
    candidate, = [r for r in rows if r["pin_binding"].get("local_number") == "2"]
    meta = json.loads((out / "findings/findings.json").read_text(encoding="utf-8"))
    run = dict(metadata=dict(meta, include_audit=True), status="completed", issue_count=len(issues))
    result = finalize(candidate, run, issues, "test-source")
    assert (result["status"] == "automatic") == (change == "original")
    if change == "original":
        assert not branches
        assert trace["reason"] is None and trace["component"]["identity"] == "ZJ1-8"
        assert set(trace["paths"]) == {"1n216", "1n219"}
        assert any(step["junction_handle"] in {"200DB", "200DC"} for step in trace["paths"]["1n219"])
        pin = candidate["pin_binding"]
        assert pin["net"]["comparison"]["status"] == "confirmed"
        assert pin["peer"]["identity"] == "1n216"
        assert pin["net"]["comparison"]["row_target"] == "1n219"
    else:
        assert len(branches) == 1, [(i.get("title"), i.get("summary")) for i in branches]
        issue = branches[0]
        assert issue["left_value"] in ("ZJ1-8", "1n219")
        if change == "destination":
            assert trace["reason"] is None and issue["severity"] == "critical"
            assert issue["right_value"] == "1n231"
        elif change == "row_destination":
            assert trace["reason"] is None and issue["severity"] == "critical"
            assert "ZJ7-8" in str(issue)
            assert not any(i["rule_id"] == "R-MANY-TO-ONE" and i["right_value"] == "1n219" for i in issues)
        elif change.startswith("stored_"):
            assert issue["severity"] == "review"
            assert issue["evidence"]["component_net"]["reason"] == "branch_facts_changed"
        else:
            assert issue["severity"] == "review"
            assert trace["reason"] == ("component_text_unverified" if change == "pin_text" else "drawn_ports_disconnected")


@pytest.fixture(scope="module")
def anonymous_sheet(tmp_path_factory):
    project = next((Path(__file__).resolve().parents[2] / "test").glob("【出原理图】*/24000 *"), None)
    config = deepcopy(DEFAULT_CONFIG)
    if not project or _detect_odafc_exe(config) is None:
        pytest.skip("Requires the optional local busbar protection drawings and ODA")
    scan = scan_project(project, config=config)
    source, = [s for s in scan.manifest.source_files if s.filename.startswith("14 ")]
    convert_source_files([source], tmp_path_factory.mktemp("anon-page"), config, logging.getLogger("test"))
    assert source.conversion_status == "converted"
    return source.dxf_path


@pytest.mark.parametrize("change", ["original", "elevation", "dangling", "remove_frame",
                                    "renumbered", "renumbered_and_synced"])
def test_zero_label_never_adopts_the_device_terminal_number(anonymous_sheet, change):
    from types import SimpleNamespace
    from dwg_audit.audit.native_component_nets import NativeContactRecords
    from dwg_audit.extract.superworks_loggen import build_wire_route_rows, read_page_wire_routes

    document = ezdxf.readfile(anonymous_sheet)
    renamed = change.startswith("renumbered")
    if change == "elevation":
        document.entitydb["EE9C"].dxf.elevation = 100
    elif change == "dangling":
        document.entitydb["EE05"].set_xdata("LD_SYMB2_TERM_TEXT_2", [(1000, "2"), (1005, "FFFFF")])
    elif change == "remove_frame":
        document.entitydb["EE9D"].discard_xdata("LD_ GROUPPARTXRECT_XRECT")
    elif renamed:
        document.entitydb["EE9D"].text = "8n"
        document.entitydb["EE06"].dxf.text = "721"
        if change == "renumbered_and_synced":
            record = document.entitydb["1E999"]
            record.reset([(tag.code, tag.value.replace("||1n||2||1001||", "||8n||2||721||")
                           if tag.code == 1 else tag.value) for tag in record.tags])
    scope = dict(file_id="F", sheet_id="S")
    data = extract_superworks_semantics(document, **scope)
    entity = document.entitydb["102C2"]
    name = document.entitydb["102E1"].dxf.name
    line = SimpleNamespace(**scope, handle="102C2", source_entity_type="LINE", source_block_name=None,
                           dxf_visible=True, start_x=entity.dxf.start.x, start_y=entity.dxf.start.y,
                           end_x=entity.dxf.end.x, end_y=entity.dxf.end.y)
    point = [90., 107.5]
    side = 0 if line.start_x == point[0] else 1
    candidate = dict(**scope, insert_handle="102E1", instance_path=f"{name}[102E1]", definition=name,
                     coordinates=[point], wire_contacts=[dict(wire_handle=line.handle, wire_side=side,
                                                             x=point[0], y=point[1])],
                     reason_codes=["TARGET_WIRE_GEOMETRY_VERIFIED"])
    index = NativePinIndex(data, [line], {("F", "S")})
    result = index.bind(candidate)
    assert result["label_reference"] == "zero" and result["local_number"] == "1"
    assert "component" not in result and result["peer"]["insert_handle"] == "EE05"
    if change == "dangling":
        assert "identity" not in result["peer"]
    else:
        assert result["peer"]["identity"] == ("8n721" if renamed else "1n1001")
    if change == "original" or renamed:
        assert result["device"]["frame_handle"] == "EE9C"
        assert result["device"]["value"] == ("8n" if renamed else "1n")
        raw = read_page_wire_routes(document, **scope)
        data.wire_route_rows, _ = build_wire_route_rows([raw], data)
        witness = NativeContactRecords(data, index).check(("F", "S"), result)
        if change == "renumbered":
            assert witness["status"] == "review" and witness["reason"] == "record_number_mismatch"
        else:
            assert witness["status"] == "verified" and witness["reference"] == "local"
    else:
        assert "device" not in result
