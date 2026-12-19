"""Counterfactuals on converted copies. Never write to the supplied DWGs."""
from copy import deepcopy
import json
import logging
from pathlib import Path

import ezdxf
import pytest

from dwg_audit import pipeline
from dwg_audit.candidate_decision import finalize
from dwg_audit.ingest.dwg_converter import _detect_odafc_exe, convert_source_files
from dwg_audit.ingest.project_scanner import scan_project
from dwg_audit.report import rerun_audit_from_findings
from dwg_audit.report.physical_coverage import read_physical_coverage
from dwg_audit.utils.config import DEFAULT_CONFIG


@pytest.fixture(scope="module")
def originals(tmp_path_factory):
    project = Path(__file__).resolve().parents[2] / "test" / "PAC-885G-H"
    config = deepcopy(DEFAULT_CONFIG)
    config["runtime"]["profile"] = "production"
    if not project.is_dir() or _detect_odafc_exe(config) is None:
        pytest.skip("Local PAC drawings and ODA required")
    scan = scan_project(project, config=config)
    files = [s for s in scan.manifest.source_files if s.filename.startswith(("14 ", "17 ", "18 "))]
    assert len(files) == 3
    scan.manifest.source_files = files
    scan.pages = [p for p in scan.pages if p.file_id in {s.file_id for s in files}]
    scan.manifest.valid_dwg_files = scan.manifest.file_count = scan.manifest.sheet_count = len(files)
    convert_source_files(files, tmp_path_factory.mktemp("candidate-dxf"), config, logging.getLogger("test"))
    assert all(s.conversion_status == "converted" for s in files)
    return project, scan, config


def _edit(scan, tmp_path, fault):
    page = "14 " if fault == "other_slot" else "17 "
    source = next(s for s in scan.manifest.source_files if s.filename.startswith(page))
    doc = ezdxf.readfile(source.dxf_path)
    if fault == "missing_junction":
        wire = doc.entitydb["349E1"]
        dots = [e for e in doc.modelspace() if e.has_xdata("LD_CONNECT_DOT") and e.dxftype() == "LWPOLYLINE"
                and abs(e[0][0] - wire.dxf.end.x) < 1 and abs(e[0][1] - wire.dxf.end.y) < 1]
        assert "3498B" in {dot.dxf.handle for dot in dots}
        for dot in dots:
            doc.modelspace().delete_entity(dot)
    elif fault == "cut_tap":
        line = doc.entitydb["349E1"]
        line.dxf.end -= (0.02, 0, 0)
    elif fault == "cut_bus":
        line = doc.entitydb["34AA8"]
        old_end = line.dxf.end
        line.dxf.end = (137.5, 230, 0)
        doc.modelspace().add_line((137.5, 229.98), old_end, dxfattribs={"layer": "CONNECT"})
    elif fault == "extra_branch":
        doc.modelspace().add_line((137.5, 265), (150, 265), dxfattribs={"layer": "CONNECT"})
    elif fault in {"peer_number", "direct_number", "other_slot"}:
        handle, old, new = {"peer_number": ("3498A", "431", "999"),
                            "direct_number": ("34985", "401", "998"),
                            "other_slot": ("2B0BB", "1", "2")}[fault]
        label = doc.entitydb[handle]
        assert label.dxf.text == old
        label.dxf.text = new
    else:
        raise AssertionError(fault)
    source.dxf_path = str(tmp_path / (fault + ".dxf"))
    doc.saveas(source.dxf_path)


@pytest.mark.parametrize("fault", ["original", "cut_tap", "cut_bus", "extra_branch", "missing_junction",
                                   "peer_number", "direct_number", "other_slot", "no_lead_expert", "no_text_expert"])
def test_physical_decision_on_one_changed_drawing(originals, tmp_path, monkeypatch, fault):
    root, source, config = originals
    scan = deepcopy(source)
    if fault.startswith("no_"):
        def unavailable():
            raise ValueError("Missing test weights")
        expert = "lead" if fault == "no_lead_expert" else "label"
        monkeypatch.setattr(f"dwg_audit.terminal_{expert}_ranker.bundled_model", unavailable)
    elif fault != "original":
        _edit(scan, tmp_path, fault)
    monkeypatch.setattr(pipeline, "scan_project", lambda *args, **kw: scan)
    monkeypatch.setattr(pipeline, "convert_source_files", lambda *args, **kw: [])
    out, = pipeline.analyze_input_root(root, tmp_path, config, logging.getLogger("test"))
    audit = rerun_audit_from_findings(out, config)
    issues = json.loads((audit / "issues.json").read_text(encoding="utf-8"))
    meta = json.loads((out / "findings/findings.json").read_text(encoding="utf-8"))
    run = dict(metadata=dict(meta, include_audit=True), status="completed", issue_count=len(issues))
    cases = list(read_physical_coverage(out / "findings", kind="port", status="candidate"))
    for case in cases:
        decision = finalize(case, run, issues, "test-source")
        assert not decision["training_eligible"] and not decision["human_confirmed"]
        assert not case["electrical_union_eligible"] and not decision["electrical_union_eligible"]
        case["decision"] = decision

    def item(wire):
        row, = [c for c in cases if c["native_evidence"].get("wire_handle") == wire]
        return row

    def auto(wire):
        return item(wire)["decision"]["status"] == "automatic"

    # A different, genuinely disconnected native net on the untouched page.
    assert not auto("38CD0") and not auto("38CD5")
    if fault == "original":
        assert auto("349E1") and auto("349CA") and auto("2B0C4") and auto("2B0C1")
        assert not auto("34A35") and not auto("34AB2")
        trace = item("349E1")["lead_trace"]
        assert trace["peer"]["identity"] == "1n431"
        assert trace["scope"] == "internal_lead" and trace["path"][0]["junction"]
        assert [step["handle"] for step in trace["path"]] == ["349E1", "34AA8"]
        assert trace["arrival_side"] == 0
        assert trace["peer"]["point"] == pytest.approx(trace["path"][-1]["segment"][:2])
        assert trace["departure"] == pytest.approx([137.5, 265])
        assert item("349E1")["pin_binding"]["relation"] == "pin_only"
        assert item("349CA")["lead_trace"]["peer"]["identity"] == "1n401"
        assert item("2B0C4")["pin_binding"]["component"]["identity"] == "1F1-1"
        assert item("2B0C1")["pin_binding"]["component"]["identity"] == "1F1-2"
    elif fault == "other_slot":
        assert not auto("2B0C4") and auto("349CA")
    elif fault == "direct_number":
        assert not auto("349CA") and auto("349E1")
    elif fault.startswith("no_"):
        assert auto("349CA") and auto("349E1")
        assert "lead" not in item("349CA")["decision"]
    else:
        assert not auto("349E1") and auto("349CA")
        if fault == "missing_junction":
            assert auto("349E0")  # A separate tap has its own visible junction.
        if fault == "cut_bus":
            assert not auto("349DD")


@pytest.fixture(scope="module")
def independent_pages(tmp_path_factory):
    root = Path(__file__).resolve().parents[2] / "test"
    project = next(root.glob("【出原理图】*/23000 *"), None)
    config = deepcopy(DEFAULT_CONFIG)
    config["runtime"]["profile"] = "production"
    if not project or _detect_odafc_exe(config) is None:
        pytest.skip("Local protection cabinet drawings and ODA required")
    scan = scan_project(project, config=config)
    files = [s for s in scan.manifest.source_files if s.filename.startswith(("11 ", "24 ", "30 "))]
    assert len(files) == 3
    scan.manifest.source_files = files
    scan.pages = [p for p in scan.pages if p.file_id in {s.file_id for s in files}]
    scan.manifest.valid_dwg_files = scan.manifest.file_count = scan.manifest.sheet_count = len(files)
    convert_source_files(files, tmp_path_factory.mktemp("witness-dxf"), config, logging.getLogger("test"))
    assert all(s.conversion_status == "converted" for s in files)
    return project, scan, config


@pytest.mark.parametrize("change", [
    "original", "custom_layer", "cut", "cut_witness", "added_branch", "wrong_remote", "wrong_number",
    "missing_view", "lead_disagrees", "missing_strip", "wrong_strip", "other_marker", "dashed", "dashed_layer",
    "frame", "border_layer", "hidden", "closed_layer", "local_conflict", "remote_conflict",
])
def test_lead_without_a_native_record_requires_independent_views(
        independent_pages, tmp_path, monkeypatch, change):
    from dwg_audit import terminal_lead_ranker

    project, source, config = independent_pages
    scan = deepcopy(source)
    if change in {"missing_view", "missing_strip"}:
        missing = "24 " if change == "missing_view" else "30 "
        files = [f for f in scan.manifest.source_files if not f.filename.startswith(missing)]
        scan.manifest.source_files = files
        scan.pages = [p for p in scan.pages if p.file_id in {f.file_id for f in files}]
        scan.manifest.valid_dwg_files = scan.manifest.file_count = scan.manifest.sheet_count = len(files)
    elif change in {"local_conflict", "remote_conflict"}:
        from dwg_audit.audit import native_pin_binding

        original_checks = native_pin_binding._peer_checks

        def checks(pairs, index, routes):
            local = change == "local_conflict"
            kind = "wire_component_mapping" if local else "component_mapping"
            row, = [r for r in pairs if r.pair_kind == kind and r.status == "pass"
                    and {r.left_value, r.right_value} == {"5n201", "5FD10"}]
            field = "sw_wire_route_conflict" if local else "terminal_identity_conflicts"
            row.evidence[field] = ["conflicting reference"]
            try:
                return original_checks(pairs, index, routes)
            finally:
                row.evidence.pop(field)

        monkeypatch.setattr(native_pin_binding, "_peer_checks", checks)
    elif change == "lead_disagrees":
        monkeypatch.setattr(terminal_lead_ranker, "compare_lead", lambda *a: dict(status="different"))
    elif change != "original":
        prefix = {"wrong_remote": "24 ", "wrong_strip": "30 ", "other_marker": "30 "}.get(change, "11 ")
        edited = next(s for s in scan.manifest.source_files if s.filename.startswith(prefix))
        drawing = ezdxf.readfile(edited.dxf_path)
        if change == "wrong_remote":
            text = drawing.entitydb["25E5D"]
            assert text.dxf.text == "5FD10"
            text.dxf.text = "5FD910"
        elif change == "wrong_number":
            text = drawing.entitydb["20FCA"]
            assert text.dxf.text == "201"
            text.dxf.text = "299"
        elif change == "wrong_strip":
            text = drawing.entitydb["FCD0"]
            assert text.dxf.text == "5n201"
            text.dxf.text = "5n299"
        elif change == "other_marker":
            text = drawing.entitydb["FCD1"]
            assert "1E2FA:2_" in text.dxf.text
            text.dxf.text = text.dxf.text.replace("1E2FA:2_", "1E2FA:1_")
        elif change in ("custom_layer", "closed_layer", "dashed_layer", "dashed"):
            drawing.layers.add("Field-test-leads")
            drawing.entitydb["1E345"].dxf.layer = "Field-test-leads"
            if change == "closed_layer":
                drawing.layers.get("Field-test-leads").off()
            elif change.startswith("dashed"):
                drawing.linetypes.add("TestDash", pattern=[.6, .4, -.2])
                entity = drawing.layers.get("Field-test-leads") if change == "dashed_layer" else drawing.entitydb["1E345"]
                entity.dxf.linetype = "TestDash"
        elif change == "hidden":
            drawing.entitydb["1E345"].dxf.invisible = 1
        elif change == "border_layer":
            if "BORDER" not in drawing.layers:
                drawing.layers.add("BORDER")
            drawing.entitydb["1E345"].dxf.layer = "BORDER"
        elif change == "frame":
            drawing.modelspace().add_lwpolyline([(112.5, 224), (112.5, 230), (120, 230), (120, 224)], close=True)
        elif change == "added_branch":
            drawing.modelspace().add_line((112.5, 226.25), (120, 226.25), dxfattribs={"layer": "0"})
        elif change == "cut_witness":
            drawing.entitydb["1E2F8"].dxf.start += (.02, 0, 0)
        elif change == "cut":
            drawing.entitydb["1E345"].dxf.end -= (0, .02, 0)
        else:
            raise AssertionError(change)
        edited.dxf_path = str(tmp_path / (change + ".dxf"))
        drawing.saveas(edited.dxf_path)
    monkeypatch.setattr(pipeline, "scan_project", lambda *args, **kw: scan)
    monkeypatch.setattr(pipeline, "convert_source_files", lambda *args, **kw: [])
    out, = pipeline.analyze_input_root(project, tmp_path, config, logging.getLogger("test"))
    audit = rerun_audit_from_findings(out, config)
    issues = json.loads((audit / "issues.json").read_text(encoding="utf-8"))
    meta = json.loads((out / "findings/findings.json").read_text(encoding="utf-8"))
    run = dict(metadata=dict(meta, include_audit=True), status="completed", issue_count=len(issues))
    records = list(read_physical_coverage(out / "findings", kind="port", status="candidate"))
    found = [r for r in records if r["insert_handle"] == "1E344" and r["pin_binding"].get("local_number") == "1"]
    if not found and change in ("closed_layer", "hidden", "border_layer"):
        return  # No observable lead remains at this marker.
    item, = found
    result = finalize(item, run, issues, "source")
    if change in ("original", "custom_layer", "lead_disagrees"):
        assert result["status"] == "automatic"
        assert "lead" not in result and result["text"] == "verified"
        trace = item["lead_trace"]
        assert trace["peer"]["identity"] == "5n201" and trace["witness_handle"] == "1E2F8"
        assert trace["witness_sheet"] == "S0024"
        assert trace["strip_pointer"]["sheet_id"] == "S0030"
        assert trace["strip_pointer"]["name"] == "5FD10"
        assert "record_id" not in trace and "native_route" not in item["pin_binding"]
        assert len(trace["path"]) == 1 and trace["path"][0]["handle"] == "1E345"
    else:
        assert result["status"] == "review"
    assert not result["electrical_union_eligible"]


def test_offset_with_unique_evidence_preserves_the_measured_gap(tmp_path, monkeypatch):
    project = next((Path(__file__).resolve().parents[2] / "test").glob("【出原理图】*/24000 *"), None)
    config = deepcopy(DEFAULT_CONFIG)
    config["runtime"]["profile"] = "production"
    if not project or _detect_odafc_exe(config) is None:
        pytest.skip("Local bus protection cabinet drawings and ODA required")
    scan = scan_project(project, config=config)
    files = [s for s in scan.manifest.source_files if s.filename.startswith("14 ")]
    assert len(files) == 1
    scan.manifest.source_files = files
    scan.pages = [p for p in scan.pages if p.file_id == files[0].file_id]
    scan.manifest.valid_dwg_files = scan.manifest.file_count = scan.manifest.sheet_count = 1
    convert_source_files(files, tmp_path / "converted", config, logging.getLogger("test"))
    assert files[0].conversion_status == "converted"
    original = ezdxf.readfile(files[0].dxf_path)
    monkeypatch.setattr(pipeline, "scan_project", lambda *a, **kw: deepcopy(scan))
    monkeypatch.setattr(pipeline, "convert_source_files", lambda *a, **kw: [])
    for change in ("original", "moved_second_lead", "cut", "unavailable", "different"):
        if change == "moved_second_lead":
            original.entitydb["1C398"].dxf.start += (.004, 0, 0)
            files[0].dxf_path = str(tmp_path / "other-lead.dxf")
            original.saveas(files[0].dxf_path)
        if change == "cut":
            line = original.entitydb["102B8"]
            # Move the actual far end, preserving the local candidate.
            line.dxf.end = (gap["marker"][0] - .02, gap["marker"][1], 0)
            files[0].dxf_path = str(tmp_path / "cut.dxf")
            original.saveas(files[0].dxf_path)
        if change in ("unavailable", "different"):
            files[0].dxf_path = str(tmp_path / "other-lead.dxf")
            monkeypatch.setattr("dwg_audit.terminal_lead_ranker.compare_lead", lambda *a: dict(status=change))
        out, = pipeline.analyze_input_root(project, tmp_path / change, config, logging.getLogger("test"))
        records = read_physical_coverage(out / "findings", kind="port", status="candidate")
        row, = [r for r in records if (r.get("native_evidence") or {}).get("wire_handle") == "102B8"]
        if change in ("cut", "unavailable", "different"):
            assert row["candidate_decision"]["status"] == "review"
            continue
        assert row["candidate_decision"]["status"] == "supported"
        assert row["candidate_decision"]["lead"]["status"] == "agrees"
        assert row["lead_trace"]["status"] == "offset"
        assert not row["lead_trace"]["electrical_union_eligible"]
        gap = row["lead_trace"]["gap"]
        assert gap["registered"] == "1n902" and gap["distance"] == pytest.approx(.009869)
        if change == "original":
            assert gap["same_offset"]["wire_handle"] == "1C398"
        else:
            assert "same_offset" not in gap
