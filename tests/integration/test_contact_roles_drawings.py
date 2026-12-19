"""Replay real switch and plate drawings. Edits are saved to isolated DXF copies."""

from copy import deepcopy
import json
import logging
from pathlib import Path

import ezdxf
import pyarrow.parquet as pq
import pytest

from dwg_audit import pipeline
from dwg_audit.ingest.dwg_converter import _detect_odafc_exe, convert_source_files
from dwg_audit.ingest.project_scanner import scan_project
from dwg_audit.report.physical_coverage import read_physical_coverage
from dwg_audit.utils.config import DEFAULT_CONFIG


@pytest.fixture(scope="module")
def cabinets(tmp_path_factory):
    base = Path(__file__).resolve().parents[2] / "test"
    config = deepcopy(DEFAULT_CONFIG)
    config["runtime"]["profile"] = "production"
    if _detect_odafc_exe(config) is None:
        pytest.skip("Requires the local ODA converter")
    result = []
    for name, pages in (("24000", ("11 ", "14 ", "17 ")), ("25000", ("12 ", "15 "))):
        root = next(base.glob("【出原理图】*/" + name + "*"), None)
        if not root:
            pytest.skip("Requires the optional local busbar cabinet drawings")
        scan = scan_project(root, config=config)
        files = [s for s in scan.manifest.source_files if s.filename.startswith(pages)]
        if len(files) != len(pages):
            pytest.skip("Original switch or plate page missing")
        scan.manifest.source_files = files
        scan.pages = [p for p in scan.pages if p.file_id in {s.file_id for s in files}]
        scan.manifest.valid_dwg_files = scan.manifest.file_count = scan.manifest.sheet_count = len(files)
        convert_source_files(files, tmp_path_factory.mktemp("contact-pages"), config, logging.getLogger("test"))
        assert all(s.conversion_status == "converted" for s in files)
        result.append((root, scan, config))
    return result


def _mutate(scan, change, tmp_path):
    prefix = "17 " if change.startswith("pointer") else "14 "
    source, = [s for s in scan.manifest.source_files if s.filename.startswith(prefix)]
    drawing = ezdxf.readfile(source.dxf_path)
    if change.startswith("pointer"):
        record = drawing.entitydb["1070B"]
        old = "102D1:1_14 跳闸出口回路1"
        new = dict(pointer_instance="102D2:1_14 跳闸出口回路1", pointer_slot="102D1:2_14 跳闸出口回路1",
                   pointer_page="102D1:1_11 跳闸出口回路1", pointer_caption="102D1:1_14 另一视图")[change]
        assert sum(old in str(t.value) for t in record.tags) == 1
        record.reset([(t.code, t.value.replace(old, new) if t.code == 1 else t.value) for t in record.tags])
    elif change == "close":
        drawing.entitydb["11084"].dxf.start = (3.75, 0, 0)
    elif change == "cut":
        lead = drawing.entitydb["102B7"]
        lead.dxf.end -= (.02, 0, 0)
    elif change == "hide":
        drawing.entitydb["1734D"].dxf.invisible = 1
    elif change == "duplicate":
        clone = drawing.entitydb["102D2"].copy()
        drawing.modelspace().add_entity(clone)
    else:
        raise AssertionError(change)
    source.dxf_path = str(tmp_path / (change + ".dxf"))
    drawing.saveas(source.dxf_path)


class Events:
    def __init__(self):
        self.records = []

    def emit(self, name, **data):
        if name.startswith("ranker_"):
            self.records.append((name, data))


def _run(cabinet, tmp_path, monkeypatch, change=None):
    project, original, config = cabinet
    scan = deepcopy(original)
    if change:
        _mutate(scan, change, tmp_path)
    monkeypatch.setattr(pipeline, "scan_project", lambda *a, **kw: scan)
    monkeypatch.setattr(pipeline, "convert_source_files", lambda *a, **kw: [])
    events = Events()
    folder, = pipeline.analyze_input_root(project, tmp_path, config, logging.getLogger("test"), event_sink=events)
    findings = folder / "findings"
    assert [e for e, _ in events.records] == ["ranker_started", "ranker_finished"]
    summary = events.records[1][1]["summary"]
    assert summary["status"] == "complete" and summary["ranked"] > 0 and not summary["audit_eligible"]
    rows = list(read_physical_coverage(findings, kind="port", status="candidate"))
    pins = {r["insert_handle"]: r for r in rows if r.get("pin_binding", {}).get("marker_handle") == "11087"
            and r["sheet_id"] in ("S0014", "S0012")}
    for row in pins.values():
        assert not row["electrical_union_eligible"]
        assert "component" not in row["pin_binding"]
    for pair in pq.read_table(findings / "pairs.parquet").to_pylist():
        assert "label_ranking" not in pair.get("evidence", "")
        assert {pair["left_value"], pair["right_value"]} not in ({"1n901", "1n902"}, {"1n903", "1n904"})
    return pins


def test_matching_handles_on_distinct_drawings_are_not_the_same_contact(cabinets, tmp_path, monkeypatch):
    roles = []
    for i, cabinet in enumerate(cabinets):
        pins = _run(cabinet, tmp_path / str(i), monkeypatch)
        first = pins["102D1"]["pin_binding"]
        role = first["contact_role"]
        assert first["local_number"] == "1" and first["peer"]["identity"] == "1n901"
        assert role["role"] == "fixed_contact" and role["opposite_number"] == "2"
        assert role["state"] == "open" and not role["electrical_union_eligible"]
        assert "opposite_lead" not in role and "plate_row" not in role
        assert ("分段" if i == 0 else "母联") in role["captions"][0]["text"]
        assert ("direct_reference" in role) == (i == 0)
        assert pins["102D1"]["label_ranking"]["subject"] == "peer"
        assert pins["102D1"]["label_ranking"]["native"] == "901"
        assert not pins["102D1"]["label_ranking"]["audit_eligible"]
        second = pins["102D2"]["pin_binding"]["contact_role"]
        assert second["plate_row"]["terminals"] == ["1n903", "1n904"]
        assert "direct_reference" not in second and second["plate_row"]["distinct_references"] >= 2
        roles.append(role)
    assert roles[0]["instance_key"] != roles[1]["instance_key"]
    assert roles[0]["instance_key"][-2:] == roles[1]["instance_key"][-2:]


@pytest.mark.parametrize("change", ["cut", "close", "hide", "duplicate", "pointer_slot", "pointer_instance",
                                    "pointer_page", "pointer_caption"])
def test_switch_copy_requires_current_physical_evidence(cabinets, tmp_path, monkeypatch, change):
    pins = _run(cabinets[0], tmp_path, monkeypatch, change)
    def role(handle):
        return pins.get(handle, {}).get("pin_binding", {}).get("contact_role")
    if change == "close":
        assert not any(role(handle) for handle in pins)
    elif change == "cut":
        assert role("102D2")["role"] == "fixed_contact"
        assert "opposite_lead" not in role("102D2") and "plate_row" not in role("102D2")
    elif change == "duplicate":
        assert not role("102D2")
    elif change == "hide":
        assert role("102D1")["role"] == "fixed_contact"
        assert all(c["handle"] != "1734D" for c in role("102D1").get("captions", ()))
    else:
        assert role("102D1") and "direct_reference" not in role("102D1")
        assert "direct_reference" not in role("102D2")
        if change == "pointer_instance":
            assert role("102D2")["reference_conflict"] and "plate_row" not in role("102D2")
