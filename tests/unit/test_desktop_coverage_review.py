import json
import sqlite3
from types import SimpleNamespace

import pytest

from dwg_audit.audit.physical_coverage import annotate_candidate_evidence
from dwg_audit.desktop.preview import render_project_preview
from dwg_audit.desktop.sidecar_entry import _run_lightweight_command
from dwg_audit.desktop.state_store import DesktopStateStore


def _project(root, run="one", sha="abc"):
    scope = dict(project_id="P", file_id="F", sheet_id="S")
    port = dict(**scope, kind="port", port_id="p", instance_path="A", coordinates=[[5, 10]],
                marker_handle="discovered:marker", coverage_status="candidate", insert_handle="I",
                evidence={"source": {"structure_id": "family"}}, wire_contacts=[{"wire_handle": "W"}])
    wire = dict(**scope, kind="wire", wire_id="w", handle="W", coordinates=[[5, 10], [8, 10]],
                coverage_status="connected_unresolved", port_ids=[], relations=[])
    return {
        "run": dict(run_id=run, session_id=run, project_id="P", project_name="name", input_root=str(root),
                    artifact_dir="", status="completed", sheet_count=2, issue_count=0, pair_count=0,
                    metadata={"physical_coverage_summary": {"ports": {"observations": 2}}}),
        "project_root": str(root), "source_hashes": {"F": sha}, "issues": [],
        "pages": [scope, {**scope, "sheet_id": "T"}],
        "geometries": [{"sheet_id": "S", "pages": [{**scope, "extent_bbox": [0, 0, 100, 100]}]}],
        "coverage": [port, wire, {**port, "port_id": "q", "instance_path": "B"},
                     {**wire, "sheet_id": "T", "wire_id": "other"}],
    }


def test_preview_highlights_the_proven_branch_only_and_preserves_direct_contact(tmp_path):
    store = DesktopStateStore(tmp_path / "state.db")
    project = _project(tmp_path)
    port, wire = project["coverage"][:2]
    port["pin_binding"] = dict(wire_handle="W", peer={"point": [8, 10]},
                               native_route={"status": "verified", "wire_handles": ["W", "B"]})
    project["coverage"].append({**wire, "wire_id": "branch", "handle": "B", "coordinates": [[7, 10], [7, 18]]})
    store.commit_session_snapshot("one", [project])
    preview = render_project_preview(project_id="P", run_id="one", output_dir=tmp_path,
                                     state_db_path=store.db_path, issue_id="coverage:p")
    assert 'data-wire="branch"' in preview["preview_svg"] and 'stroke-dasharray="6 4"' in preview["preview_svg"]
    assert 'data-wire="other"' not in preview["preview_svg"]
    assert len(port["wire_contacts"]) == 1


def test_review_round_trip_and_replay_after_snapshot_replacement(tmp_path, capsys):
    db = tmp_path / "desktop.db"
    store = DesktopStateStore(db)
    store.commit_session_snapshot("one", [_project(tmp_path)])

    def cli(command, *args, run="one"):
        assert _run_lightweight_command([command, "--state-db", str(db), "--project-id", "P", "--run-id", run, *args])
        return json.loads(capsys.readouterr().out)

    page = cli("load-result-coverage", "--kind", "port", "--status-filter", "candidate", "--sheet-id", "S",
               "--limit", "1", "--offset", "1", "--decision-filter", "pending")
    assert page["available"] and page["total"] == 2 and page["items"][0]["item_id"] == "q"
    assert cli("load-result-coverage", "--search", "family")["total"] == 2
    assert cli("load-result-coverage", "--kind", "wire", "--sheet-id", "T")["total"] == 1
    decision = cli("set-coverage-decision", "--item-id", "p", "--action", "confirm",
                   "--contact", "confirmed", "--note", "图纸核对")
    assert decision["item"]["decision"]["note"] == "图纸核对"
    assert decision["alternatives"][0]["item_id"] == "w"
    assert cli("load-coverage-detail", "--item-id", "q")["hints"][0]["item_id"] == "p"
    assert cli("load-result-coverage", "--decision-filter", "reviewed")["reviewed_count"] == 1
    assert cli("export-coverage-learning")["counts"]["samples"] == 2
    for run, root, sha, count in [("two", tmp_path / "other", "abc", 0), ("three", tmp_path, "new", 0),
                                  ("four", tmp_path, "abc", 1)]:
        store.commit_session_snapshot(run, [_project(root, run, sha)])
        assert cli("export-coverage-learning", run=run)["counts"]["events"] == count
    assert cli("load-coverage-detail", "--item-id", "p", run="four")["item"]["decision"]["run_id"] == "one"
    assert cli("load-result-coverage", run="four")["summary"]["ports"]["observations"] == 2
    for action in ("duplicate", "uncertain", "reject", "undo"):
        detail = cli("set-coverage-decision", "--item-id", "p", "--action", action, run="four")
        assert detail["history"][0]["action"] == action
        assert cli("export-coverage-learning", run="four")["counts"]["samples"] == int(action == "reject")
    assert len(detail["history"]) == 5 and detail["item"]["decision"] is None
    with pytest.raises(ValueError):
        store.coverage_request("P", "one", "set-coverage-decision", item_id="p", action="confirm")
    store.purge_project("P")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM coverage_reviews").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM coverage_items").fetchone()[0] == 0


def test_ranker_is_visible_but_cannot_invalidate_or_label_manual_observations(tmp_path):
    store = DesktopStateStore(tmp_path / "desktop.db")
    first = _project(tmp_path)
    port, wire = first["coverage"][:2]
    port["label_ranking"] = dict(model="trial", status="missing_target")
    port["pin_binding"] = dict(contact_role=dict(role="fixed_contact", opposite_point=[15, 10],
        opposite_lead={"peer": {"point": [45, 10]}}, captions=[{"center": [25, 16]}]))
    wire["port_ids"] = ["p"]
    store.commit_session_snapshot("one", [first])
    load = store.coverage_request
    assert load("P", "one", "load-result-coverage", decision_filter="ranker_difference")["total"] == 1
    preview = load("P", "one", "coverage-preview", item_id="p")
    assert preview["bbox"] == (5, 10, 45, 16)
    assert [w["handle"] for w in preview["coverage"]["wires"]] == ["W"]
    for item_id in ("p", "w"):
        load("P", "one", "set-coverage-decision", item_id=item_id, action="confirm", contact="confirmed")
    with sqlite3.connect(store.db_path) as conn:
        saved = [r[0] for r in conn.execute("SELECT evidence FROM coverage_reviews")]
        assert len(saved) == 2 and "label_ranking" not in "".join(saved)
    for run in ("second", "third"):
        next_project = _project(tmp_path, run)
        next_project["coverage"][0]["pin_binding"] = port["pin_binding"]
        next_project["coverage"][1]["port_ids"] = ["p"]
        if run == "second":
            next_project["coverage"][0]["label_ranking"] = dict(model="revision", status="ranked", agrees=True)
        store.commit_session_snapshot(run, [next_project])
        assert load("P", run, "load-result-coverage", decision_filter="ranker_difference")["total"] == 0
        assert load("P", run, "load-result-coverage", decision_filter="reviewed")["total"] == 2
        assert "label_ranking" not in json.dumps(load("P", run, "export-coverage-learning"))


def test_ranker_filters_separate_unscored_contacts_and_ties_without_creating_labels(tmp_path, capsys):
    store = DesktopStateStore(tmp_path / "scoped.db")
    project = _project(tmp_path)
    first, _, second, _ = project["coverage"]
    first["label_ranking"] = dict(status="no_reference", reason="shared_label")
    second["label_ranking"] = dict(status="tied", candidates=[{"value": "7"}, {"value": "8"}])
    store.commit_session_snapshot("one", [project])
    for option, expected in (("ranker_no_reference", ["p"]), ("ranker_tied", ["q"]),
                             ("ranker_difference", []), ("reviewed", [])):
        assert _run_lightweight_command(["load-result-coverage", "--state-db", str(store.db_path),
            "--project-id", "P", "--run-id", "one", "--decision-filter", option])
        data = json.loads(capsys.readouterr().out)
        assert [item["item_id"] for item in data["items"]] == expected
    store.coverage_request("P", "one", "set-coverage-decision", item_id="q", action="uncertain")
    assert "label_ranking" not in json.dumps(store.coverage_request("P", "one", "export-coverage-learning"))


def test_ranker_filters_distinguish_local_reference_from_multilead_inference(tmp_path, capsys):
    store = DesktopStateStore(tmp_path / "scoped.db")
    project = _project(tmp_path)
    first, _, second, _ = project["coverage"]
    first["label_ranking"] = dict(local_pin=True, native="431", status="single_reference", lead_count=2)
    second["label_ranking"] = dict(status="ranked", agrees=True, lead_count=2, symbol_display=True)
    store.commit_session_snapshot("one", [project])
    for decision_filter, expected in (("ranker_local_pin", ["p"]), ("ranker_multi_lead", ["q"]),
                                      ("ranker_symbol_display", ["q"]), ("ranker_difference", [])):
        assert _run_lightweight_command(["load-result-coverage", "--state-db", str(store.db_path),
            "--project-id", "P", "--run-id", "one", "--decision-filter", decision_filter])
        data = json.loads(capsys.readouterr().out)
        assert [row["item_id"] for row in data["items"]] == expected


def test_ranker_filters_keep_unverified_display_and_changed_view_separate(tmp_path, capsys):
    store = DesktopStateStore(tmp_path / "scoped.db")
    project = _project(tmp_path)
    first, _, second, _ = project["coverage"]
    first["label_ranking"] = dict(symbol_display=True, native="X3", status="symbol_reference")
    second["label_ranking"] = dict(status="ranked", agrees=True, view_changed=True)
    store.commit_session_snapshot("one", [project])
    for option, expected in (("ranker_symbol_display", ["p"]), ("ranker_view_changed", ["q"]),
                             ("ranker_local_pin", []), ("ranker_difference", [])):
        assert _run_lightweight_command(["load-result-coverage", "--state-db", str(store.db_path),
            "--project-id", "P", "--run-id", "one", "--decision-filter", option])
        data = json.loads(capsys.readouterr().out)
        assert [row["item_id"] for row in data["items"]] == expected


def test_correction_requires_matching_target_and_updated_evidence(tmp_path):
    store = DesktopStateStore(tmp_path / "desktop.db")
    store.commit_session_snapshot("one", [_project(tmp_path)])
    for target in (None, "other", "q", "missing"):
        with pytest.raises(ValueError):
            store.coverage_request("P", "one", "set-coverage-decision", item_id="p",
                                   action="correct", alternative_id=target)
    assert store.coverage_request("P", "one", "load-coverage-detail", item_id="p",
                                  alternative_search="missing")["alternatives"] == []
    store.coverage_request("P", "one", "set-coverage-decision", item_id="p", action="confirm")
    store.coverage_request("P", "one", "set-coverage-decision", item_id="p", action="correct",
                           alternative_id="w", contact="confirmed")
    assert store.coverage_request("P", "one", "export-coverage-learning")["counts"]["samples"] == 1
    changed = _project(tmp_path, "two")
    changed["coverage"][1]["coordinates"][1] = [25, 10]
    store.commit_session_snapshot("two", [changed])
    assert store.coverage_request("P", "two", "export-coverage-learning")["counts"]["events"] == 0
    assert store.coverage_request("P", "two", "load-coverage-detail", item_id="p")["item"]["decision"] is None
    del changed["coverage"]
    store.commit_session_snapshot("two", [changed])
    assert not store.coverage_request("P", "two", "load-result-coverage")["available"]
    store.purge_project("P")
    store.commit_session_snapshot("three", [_project(tmp_path, "three")])
    assert store.coverage_request("P", "three", "export-coverage-learning")["counts"]["events"] == 0


def test_physical_coverage_overlay_uses_actual_contact_and_rejects_other_sheet(tmp_path):
    store = DesktopStateStore(tmp_path / "desktop.db")
    project = _project(tmp_path)
    port, wire = project["coverage"][:2]
    wire["relations"].append({"id": "pair", "status": "review"})
    scope = dict(file_id="F", sheet_id="S")
    primitive = SimpleNamespace(**scope, source_entity_type="LWPOLYLINE", nested_path="A", primitive_kind="ARC",
                                world_geometry_json='{"center":[5,10,0]}', entity_handle="A1")
    pins = dict(**scope, insert_handle="I", termpoints=[{"number": "2", "a": [4, 10], "b": [6, 10]}])
    link = dict(**scope, element_insert_handle="I", element_port_number="2", wire_handle="W", link_id="link")
    annotate_candidate_evidence([port], [wire], [primitive], [pins], [link, {**link, "link_id": "bad", "sheet_id": "T"}])
    assert port["native_evidence"] == dict(marker_observed=True, terminal_handle="A1", port_number="2",
                                           wire_id="w", wire_handle="W", pairs=[{"id": "pair", "status": "review"}],
                                           internal_links=["link"])
    assert port["coverage_status"] == "candidate"
    store.commit_session_snapshot("one", [project])
    kwargs = dict(project_id="P", run_id="one", output_dir=tmp_path, state_db_path=store.db_path)
    preview = render_project_preview(**kwargs, issue_id="coverage:p")
    assert preview["source"] == "sqlite_geometry"
    x0, y0, x1, y1 = preview["focus_bbox"]
    assert [(x0 + x1) / 2, (y0 + y1) / 2] == pytest.approx([5, 10])
    assert 'data-port="p"' in preview["preview_svg"] and 'data-wire="w"' in preview["preview_svg"]
    assert 'data-wire="w"' in render_project_preview(**kwargs, issue_id="coverage:w")["preview_svg"]
    with pytest.raises(ValueError):
        render_project_preview(**kwargs, sheet_id="T", issue_id="coverage:p")
    store.replace_preview_geometries("one", [])
    assert render_project_preview(**kwargs, issue_id="coverage:p")["geometry_missing"]
