"""Replay original CAD observations and known faults in isolated DXF copies.

The optional local corpus is not an independently labelled error gold set.
The destination mutation below is a known inconsistency introduced by the test.
"""
from copy import deepcopy
from dataclasses import replace
import logging
from pathlib import Path

import ezdxf
import pytest

from dwg_audit.audit.recognition_coordinator import SharedRecognitionContext, finalize_evidence
from dwg_audit.audit.rules import build_issues
from dwg_audit.audit.superworks_extractor import extract_superworks_pairs, supersede_legacy_duplicates_of_sw
from dwg_audit.audit.table_extractor import extract_table_pairs
from dwg_audit.audit.terminal_identity import reconcile_backplate_identities
from dwg_audit.extract.cad_extract import extract_cad_artifacts
from dwg_audit.ingest.dwg_converter import convert_source_files, _detect_odafc_exe
from dwg_audit.ingest.project_scanner import scan_project
from dwg_audit.page_classifier import classify_pages
from dwg_audit.page_router import enrich_pages_from_classifications
from dwg_audit.utils.config import DEFAULT_CONFIG


@pytest.fixture(scope="module")
def real_backplates(tmp_path_factory):
    root = Path(__file__).resolve().parents[2]
    project = root / "test/PAC-885G-H"
    if not project.is_dir():
        pytest.skip("Optional original CAD corpus is unavailable")
    config = deepcopy(DEFAULT_CONFIG)
    config["runtime"]["profile"] = "production"
    scan = scan_project(project, config)
    selected = [source for source in scan.manifest.source_files if source.filename.startswith(("23 ", "24 "))]
    if len(selected) != 2:
        pytest.skip("Original paired backplate pages are unavailable")
    missing = []
    for source in selected:
        candidates = [root / ".tmp/identity-flow/dxf" / f"{source.sha256}.dxf",
                      root / ".tmp/connector-evidence" / f"{Path(source.filename).stem}.dxf"]
        cached = next((path for path in candidates if path.is_file()), None)
        if cached:
            source.dxf_path, source.conversion_status = str(cached), "converted"
        else:
            missing.append(source)
    if missing:
        if _detect_odafc_exe(config) is None:
            pytest.skip("ODA is required to convert the optional original DWG corpus")
        convert_source_files(missing, tmp_path_factory.mktemp("real-cad"), config, logging.getLogger("real-cad"))
    assert all(source.conversion_status == "converted" for source in selected)
    return scan, selected, config


def recognize(scan, sources, config):
    extraction = extract_cad_artifacts(scan, sources, config, logging.getLogger("real-cad"),
                                       include_canonical_scenes=False)
    texts, lines, blocks, polylines, pages, _ = extraction
    enrich_pages_from_classifications(pages, classify_pages(pages, texts, lines, polylines, blocks, config))
    context = SharedRecognitionContext.create(texts, lines=lines)
    table, _ = extract_table_pairs(texts, lines, polylines, pages, config)
    native, _, _ = extract_superworks_pairs(extraction.superworks, pages=pages, texts=texts, lines=lines,
        line_groups=[], pairs=[], table_mappings=[], native_only=True)
    pairs = reconcile_backplate_identities([*table, *native], context)
    pairs, _ = supersede_legacy_duplicates_of_sw(pairs, [])
    finalize_evidence(pairs, context)
    return pairs, build_issues(pairs, [], pages, config)


def isolated_scan(original, sources):
    scan = deepcopy(original)
    original_pages = {page.file_id: page for page in original.pages}
    scan.pages = [replace(original_pages[source.file_id], file_id=f"F{i}", sheet_id=f"S{i}")
                  for i, source in enumerate(sources)]
    selected = [replace(source, file_id=f"F{i}") for i, source in enumerate(sources)]
    scan.manifest.source_files = selected
    return scan, selected


def test_original_same_model_modules_remain_separate(real_backplates):
    original, sources, config = real_backplates
    scan, selected = isolated_scan(original, sources)
    pairs, issues = recognize(scan, selected, config)
    active = {(pair.left_value, pair.right_value) for pair in pairs if pair.status == "pass"}
    assert {("1n1205", "1CD3"), ("1n1305", "1CD9")} <= active
    assert not any(issue.rule_id == "R-CROSS-PAGE-CONFLICT" for issue in issues)


@pytest.mark.parametrize("change", ["none", "visible_layer", "destination", "missing_slot_with_destination"])
def test_real_drawing_copy_preserves_identity_and_detects_changed_destination(real_backplates, tmp_path, change):
    original, sources, config = real_backplates
    # Two views of the same engineering terminal have separate CAD observations.
    scan, selected = isolated_scan(original, [sources[0], sources[0]])
    document = ezdxf.readfile(sources[0].dxf_path)
    if change in {"destination", "missing_slot_with_destination"}:
        matching = [text for text in document.modelspace().query("TEXT") if text.dxf.text == "1CD3"]
        assert len(matching) == 1
        matching[0].dxf.text = "1CD903"
    if change in {"visible_layer", "missing_slot_with_destination"}:
        if change == "visible_layer":
            document.layers.new("VISIBLE_CONNECTOR_LABELS")
        changed = 0
        for block in document.blocks:
            for header in list(block.query("TEXT")):
                if header.dxf.text != "NCK305":
                    continue
                slots = [text for text in block.query("TEXT") if text.dxf.text == "12"
                         and abs(text.dxf.insert.y - header.dxf.insert.y) < .01
                         and 0 < header.dxf.insert.x - text.dxf.insert.x < 20]
                assert len(slots) == 1
                if change == "visible_layer":
                    header.dxf.layer = slots[0].dxf.layer = "VISIBLE_CONNECTOR_LABELS"
                else:
                    slots[0].dxf.text = "?"
                changed += 1
        assert changed == 1
    copy = tmp_path / "isolated-view.dxf"
    document.saveas(copy)
    selected[1].dxf_path = str(copy)
    pairs, issues = recognize(scan, selected, config)
    cross_page = [issue for issue in issues if issue.rule_id == "R-CROSS-PAGE-CONFLICT"]
    if change == "destination":
        assert len(cross_page) == 1
        assert cross_page[0].severity == "critical"
        assert set(cross_page[0].evidence["conflicting_values"]) == {"1CD3", "1CD903"}
        assert cross_page[0].left_value == "1n1205"
    else:
        assert cross_page == []
    if change == "missing_slot_with_destination":
        gaps = [issue for issue in issues if issue.rule_id == "R-TERMINAL-IDENTITY"]
        assert gaps
        assert any(pair.file_id == "F1" and pair.right_value == "1CD903" and pair.status == "review"
                   for pair in pairs)
        assert not any(pair.file_id == "F1" and pair.left_value == "1n1205" and pair.status == "pass"
                       for pair in pairs)
        return
    active = [pair for pair in pairs if pair.status == "pass" and pair.left_value == "1n1205"]
    assert len({pair.file_id for pair in active}) == 2
