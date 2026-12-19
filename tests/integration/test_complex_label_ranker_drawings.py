"""Exercise the advisory model on real switches, rotated pins and crowded rows."""

from copy import deepcopy
import logging
from pathlib import Path
from types import SimpleNamespace

import ezdxf
import pytest

from dwg_audit import terminal_label_ranker as ranker
from dwg_audit.extract.cad_extract import extract_cad_artifacts
from dwg_audit.extract.text_geometry import cad_text_geometry
from dwg_audit.ingest.dwg_converter import _detect_odafc_exe, convert_source_files
from dwg_audit.ingest.project_scanner import scan_project
from dwg_audit.report.train_terminal_ranker import usable
from dwg_audit.utils.config import DEFAULT_CONFIG


@pytest.fixture(scope="module")
def pages(tmp_path_factory):
    root = Path(__file__).resolve().parents[2] / "test"
    if not _detect_odafc_exe(DEFAULT_CONFIG):
        pytest.skip("Requires the local ODA converter")
    result = {}
    for pattern, names in (
        ("【出原理图】*/26000 *", ("04 交流回路图", "09 操作箱原理图1")),
        ("【出原理图】*/11000 *", ("08 通信管理机回路图",)),
        ("【出原理图】*/10000 *", ("07 交换机回路图",)),
        ("【出原理图】*/16000 *", ("07 电压并列回路1",)),
        ("PAC-885G-H", ("19 跳闸出口回路",)),
        ("110kV变压器保护柜/WBH-812E*", ("12 非电量信号回路",)),
        ("正式典设/GJ-73 */110kV线路保护柜*双跳圈*", ("10 操作回路原理图2",)),
        ("正式典设/GJ-76 */带操作箱/*保护C柜(2圈变 2分支 *)", ("13 高压侧操作箱原理图2", "06 压板及功能接点开入图1")),
        ("正式典设/GJ-75 */不带TSB/*单母三分段+失灵*", ("15 跳闸出口回路1",)),
        ("正式典设/GJ-81 */发电机保护测控柜*火电站带手合手跳开关", ("13 发电机操作回路图",)),
        ("正式典设/GJ-81 */发电机保护柜*水电站不带手合手跳开关", ("06 交流回路图",)),
    ):
        project = next(root.glob(pattern), None)
        if not project:
            continue
        scan = scan_project(project, config=DEFAULT_CONFIG)
        sources = [s for s in scan.manifest.source_files if Path(s.filename).stem in names]
        if not sources:
            continue
        convert_source_files(sources, tmp_path_factory.mktemp("ranker"), DEFAULT_CONFIG, logging.getLogger("test"))
        for source in sources:
            assert source.conversion_status == "converted"
            result[Path(source.filename).stem] = scan, source
    return result


def _replay(pages, page, tmp_path, change=None, *, displays=None):
    matches = [key for key in pages if key.startswith(page)]
    if not matches:
        pytest.skip(f"Missing optional local drawing {page}")
    name, = matches
    scan, source = deepcopy(pages[name])
    if change:
        doc = ezdxf.readfile(source.dxf_path)
        change(doc)
        source.dxf_path = str(tmp_path / "copy.dxf")
        doc.saveas(source.dxf_path)
    cad = extract_cad_artifacts(scan, [source], DEFAULT_CONFIG, logging.getLogger("test"),
                                include_canonical_scenes=False)
    sw = cad.superworks
    assert sw.ports
    windows = ranker.label_windows(sw.ports, cad.texts, cad.lines, symbols=sw.symbols,
                                   nonplanar=sw.nonplanar_lines, native_refs=sw.native_symbol_refs,
                                   unranked_displays=displays)
    return {(w.owner, w.port_id.rsplit(":", 1)[-1]): w for w in windows}


def test_nearby_opposite_label_does_not_steal_shared_symbol_text(pages, tmp_path):
    group = _replay(pages, "04", tmp_path)["/14E24", "2"]
    assert group.labels[group.target].value == "8ID7"
    assert group.labels[min(range(len(group.labels)), key=lambda i: group.features[i][5])].value == "8ID8"
    assert ranker.rank_window(ranker.bundled_model(), group)["top_handle"] == "14E25"

    def move_text(doc):
        # Keep the CAD pointers in place but swap the two visible labels.
        a, b = doc.entitydb["14E25"], doc.entitydb["1C8AB"]
        delta = b.dxf.insert - a.dxf.insert
        a.translate(*delta)
        b.translate(*-delta)

    altered = _replay(pages, "04", tmp_path, move_text)["/14E24", "2"]
    result = ranker.rank_window(ranker.bundled_model(), altered)
    assert not result["agrees"] and result["native_handle"] == "14E25"
    assert not result["audit_eligible"] and not result["training_eligible"]


@pytest.mark.parametrize("fault", ["cut", "overlap", "height"])
def test_each_branch_must_reach_the_same_marker(pages, tmp_path, fault):
    def at_contact(groups):
        return [g for g in groups.values() if g.owner == "/39DCC" and len(g.wires) > 1]

    group, = at_contact(_replay(pages, "09", tmp_path))
    assert set(group.wires) == {("39DFA", 0), ("39E04", 0)}
    assert ranker.rank_window(ranker.bundled_model(), group)["top"] == "829"

    def mutate(doc):
        lead = doc.entitydb["39DFA"]
        if fault == "cut":
            lead.dxf.start += (0.015, 0, 0)
        elif fault == "overlap":
            doc.modelspace().add_entity(lead.copy())
        else:
            lead.dxf.end += (0, 0, 1)

    assert not at_contact(_replay(pages, "09", tmp_path, mutate))


def test_rotated_pin_with_missing_equipment_label_requires_its_own_slot(pages, tmp_path):
    original = _replay(pages, "13 高压侧", tmp_path)
    for slot in ("1", "2"):
        group = original["/1A196", slot]
        assert group.local_pin and not usable(group)
        assert {label.value for label in group.labels} == {"431", "831"}
        assert ranker.rank_window(ranker.bundled_model(), group)["top_handle"] == "1A197"

    def sever_reference(doc):
        # Both slots used the same label. Slot 2 cannot lend it back to slot 1.
        doc.entitydb["1A196"].set_xdata("LD_SYMB2_TERM_TEXT_1", [(1000, "1"), (1005, "0")])

    changed = _replay(pages, "13 高压侧", tmp_path, sever_reference)
    assert ("/1A196", "1") not in changed
    assert changed["/1A196", "2"].local_pin


def test_remote_cad_reference_is_not_replaced_by_next_row(pages, tmp_path):
    groups = _replay(pages, "15", tmp_path)
    for slot in ("1", "2"):
        group = groups["/ECA4", slot]
        assert group.outside_reference[:2] == ("ECA5", "903")
        assert group.target is None and not usable(group)
        assert ranker.rank_window(ranker.bundled_model(), group) is None


def test_adjacent_long_ranges_above_and_below_a_row(pages, tmp_path):
    groups = _replay(pages, "07 电压并列", tmp_path)
    before = [g for (owner, _), g in groups.items() if owner == "/170E1"
              and any(l.handle == "170E0" for l in g.labels)]
    assert before
    for g in before:
        result = ranker.rank_window(ranker.bundled_model(), g)
        assert result["native"] == result["top"] == "7U1D37~38"
        assert result["top_handle"] == "170E2"

    def raise_neighbor(doc):
        doc.entitydb["170E0"].dxf.insert += (0, 0, 2.)

    # Identical on a 2D preview, but the raised neighbour cannot compete.
    changed = _replay(pages, "07 电压并列", tmp_path, raise_neighbor)
    for g in before:
        new = changed[g.owner, g.port_id.rsplit(":", 1)[-1]]
        assert {l.handle for l in new.labels} == {l.handle for l in g.labels} - {"170E0"}
        assert new.labels[new.target].handle == "170E2"


def test_swapping_only_reciprocal_links_does_not_teach_the_network_the_answer(pages, tmp_path):
    def exchange_links(doc):
        # Both directions remain syntactically valid. No visible object moves.
        for symbol, text in (("170E1", "170E0"), ("170DF", "170E2")):
            doc.entitydb[symbol].set_xdata("LD_SYMB2_LABEL", [(1005, text)])
            doc.entitydb[text].set_xdata("LD_SYMB2_LABEL", [(1005, symbol)])

    model = ranker.bundled_model()
    key = ("/170E1", "3")
    before = _replay(pages, "07 电压并列", tmp_path)[key]
    after = _replay(pages, "07 电压并列", tmp_path, exchange_links)[key]
    assert before.target != after.target
    assert [l.handle for l in before.labels] == [l.handle for l in after.labels]
    for original, changed in zip(ranker.view_scores(model, before), ranker.view_scores(model, after)):
        assert original == pytest.approx(changed, abs=1e-9)
    result = ranker.rank_window(model, after)
    assert result["top_handle"] == ranker.rank_window(model, before)["top_handle"] == "170E2"
    assert result["native_handle"] == "170E0" and not result["agrees"]
    assert not result["audit_eligible"] and not result["training_eligible"]


def test_rotated_labels_at_row_end_are_consistent_across_both_contacts(pages, tmp_path):
    groups = _replay(pages, "08", tmp_path)
    for owner, label in (("/29B4E", "29B54"), ("/29C5E", "29C64")):
        observations = [g for g in groups.values() if g.owner == owner]
        assert len(observations) == (1 if owner == "/29B4E" else 2)
        for g in observations:
            result = ranker.rank_window(ranker.bundled_model(), g)
            assert result["agrees"] and result["top_handle"] == label


def test_whole_symbol_marking_loses_exclusivity_on_second_reverse_owner(pages, tmp_path):
    original = _replay(pages, "19", tmp_path)
    for slot in ("1", "2"):
        g = original["/35CF6", slot]
        assert g.symbol_display and not g.local_pin and not usable(g)
        assert g.labels[g.target].value == "1n1302"

    def share_label(doc):
        text = doc.entitydb["35D04"]
        app = "LD_SYMB2_LABEL"
        text.set_xdata(app, [*text.get_xdata(app), (1005, "35CFE")])

    changed = _replay(pages, "19", tmp_path, share_label)
    assert not any(g.owner == "/35CF6" for g in changed.values())


def test_offset_leads_preserve_only_the_symbols_own_label(pages, tmp_path):
    displays = {}
    groups = _replay(pages, "12", tmp_path, displays=displays)
    assert not any(g.owner == "/2CE0F" for g in groups.values())
    observations = [label for owner, label in displays.values() if owner == "/2CE0F"]
    assert len(observations) == 2
    assert {(t.value, t.handle) for t in observations} == {("1-2n427", "2CE34")}


def test_other_contact_cannot_vote_after_its_wire_is_severed(pages, tmp_path):
    model = ranker.bundled_model()
    original = _replay(pages, "13 发电机", tmp_path)
    group = original["/302F3", "2"]
    result = ranker.rank_window(model, group)
    assert result["other_markers"] == ["D516"] and result["view_count"] == 2
    assert result["top_handle"] == result["native_handle"] == "30301"
    assert not result.get("view_changed") and not result["audit_eligible"]

    def sever_sibling(doc):
        doc.entitydb["304CE"].dxf.end += (.03, 0, 0)

    changed = _replay(pages, "13 发电机", tmp_path, sever_sibling)
    assert ("/302F3", "1") not in changed
    remaining = changed["/302F3", "2"]
    assert not remaining.other_views
    alone = ranker.rank_window(model, remaining)
    assert alone["top_handle"] == alone["native_handle"] == "30301"
    assert not alone.get("other_markers") and not alone["audit_eligible"]


def test_severed_second_view_restores_a_real_solo_disagreement(pages, tmp_path):
    model = ranker.bundled_model()
    group = _replay(pages, "10 操作回路", tmp_path)["/18B66", "1"]
    result = ranker.rank_window(model, group)
    assert result["other_markers"] == ["D98D"] and result["view_count"] == 2
    assert result["top"] == result["native"] == "4Q2D5"
    assert result["individual_top"] == "1CD3" and result["view_changed"]

    def sever_sibling(doc):
        doc.entitydb["18B93"].dxf.start += (.03, 0, 0)

    changed = _replay(pages, "10 操作回路", tmp_path, sever_sibling)
    assert ("/18B66", "3") not in changed
    remaining = changed["/18B66", "1"]
    assert not remaining.other_views
    alone = ranker.rank_window(model, remaining)
    assert not alone["agrees"] and alone["top_handle"] == result["individual_top_handle"]
    assert alone["native_handle"] == result["native_handle"] and not alone["audit_eligible"]


def test_dense_right_aligned_row_keeps_its_column_when_reanchored(pages, tmp_path):
    model = ranker.bundled_model()
    before = _replay(pages, "06 压板", tmp_path)

    def center_attachments(doc):
        for handle in ("20A96", "20A98", "20A9A", "20A9C"):
            entity = doc.entitydb[handle]
            layout = cad_text_geometry(entity)
            assert layout["attachment_point"] == 6
            center = tuple(sum(x) / 4 for x in zip(*layout["corners"]))
            entity.dxf.attachment_point = 5
            entity.dxf.insert = (*center, 0)

    after = _replay(pages, "06 压板", tmp_path, center_attachments)
    for owner, expected in (("/20A4A", "5FD39"), ("/20A58", "5FD40")):
        for slot in ("2", "4"):
            original, changed = before[owner, slot], after[owner, slot]
            a, b = original.labels[original.target], changed.labels[changed.target]
            assert a.center == pytest.approx(b.center) and a.attachment != b.attachment
            for g in (original, changed):
                result = ranker.rank_window(model, g)
                assert result["top"] == result["native"] == expected
                assert not result["audit_eligible"] and not result["training_eligible"]


def test_lan_label_with_no_pin_fields_and_blank_slots_on_a_range(pages, tmp_path):
    for page, owner, expected in (("07 交换机", "/11F9E", "2-25nLAN1"), ("06 交流", "/42D5D", "1UD1~2")):
        groups = _replay(pages, page, tmp_path)
        attached = [g for g in groups.values() if g.owner == owner]
        assert attached and all(g.symbol_display and not usable(g) for g in attached)
        assert {g.labels[g.target].value for g in attached} == {expected}

    def corrupt_slot(doc):
        doc.entitydb["11F9E"].set_xdata("LD_SYMB2_TERM_TEXT_1", [(1000, "1"), (1005, "ABCD0")])

    changed = _replay(pages, "07 交换机", tmp_path, corrupt_slot)
    assert not any(g.owner == "/11F9E" for g in changed.values())


def test_superimposed_numbers_remain_inspectable_until_separated_in_a_drawing_copy(tmp_path):
    root = Path(__file__).resolve().parents[2] / "test"
    project = next(root.glob("【出原理图】*/30000 *"), None)
    if not project or not _detect_odafc_exe(DEFAULT_CONFIG):
        pytest.skip("Requires the local substation drawing and ODA converter")
    scan = scan_project(project, config=DEFAULT_CONFIG)
    source = next((s for s in scan.manifest.source_files if Path(s.filename).stem == "04 交流回路图"), None)
    if not source:
        pytest.skip("Missing optional AC circuit drawing")
    log = logging.getLogger("test")
    convert_source_files([source], tmp_path, DEFAULT_CONFIG, log)
    assert source.conversion_status == "converted"

    def observe(page):
        cad = extract_cad_artifacts(deepcopy(scan), [page], DEFAULT_CONFIG, log, include_canonical_scenes=False)
        pins = [p for p in cad.superworks.ports if p.insert_handle == "252ED" and p.marker_handle in ("1A775", "1A779")]
        assert len(pins) == 2
        items = [dict(file_id=p.file_id, sheet_id=p.sheet_id, producer_ids=[p.record_id]) for p in pins]
        summary = ranker.compare_terminal_labels(cad, SimpleNamespace(ports=items))
        assert {p.endpoint_identity for p in pins} == {"2-JD6"}
        return summary, items

    before, rows = observe(deepcopy(source))
    assert before["tied_items"] == 2
    for item in rows:
        hint = item["label_ranking"]
        assert hint["status"] == "tied" and hint["native"] == "2-JD6"
        assert {c["value"] for c in hint["candidates"]} == {"2-JD5", "2-JD6"}
        assert "top" not in hint and not hint["audit_eligible"] and not hint["training_eligible"]
    doc = ezdxf.readfile(source.dxf_path)
    doc.entitydb["26989"].translate(40, 0, 0)
    copy = deepcopy(source)
    copy.dxf_path = str(tmp_path / "separate-labels.dxf")
    doc.saveas(copy.dxf_path)
    after, rows = observe(copy)
    assert after["tied_items"] == 0
    assert all("label_ranking" not in item for item in rows)  # One ordinary candidate remains.
