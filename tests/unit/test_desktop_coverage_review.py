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


def _supported_project(root, run="one", sha="source"):
    project = _project(root, run, sha)
    project["run"]["metadata"].update(include_audit=True, clean_conclusion_allowed=True,
                                       analysis_status="COMPLETE")
    item = project["coverage"][0]
    item.update(electrical_union_eligible=False, in_audit_scope=True,
                pin_binding=dict(local_number="1", insert_handle="I", point=[5, 10]),
                native_evidence=dict(wire_id="w", pairs=[]),
                label_ranking=dict(subject="peer", status="verified_reference", distance=1, height=1,
                                   native="QD1", native_handle="L", model="text"),
                lead_trace=dict(status="verified", scope="internal_lead", electrical_union_eligible=False, arrival_side=1,
                                path=[dict(handle="W", segment=[5, 10, 8, 10])], wire_handles=["W"],
                                peer=dict(port_id="peer", category="端子", identity="QD1", label_handle="L",
                                          insert_handle="J", point=[8, 10])),
                candidate_decision=dict(status="supported", version="physical-contact-v3",
                                        electrical_union_eligible=False, human_confirmed=False,
                                        training_eligible=False, reason="awaiting_audit", scope="internal_lead",
                                        lead=dict(status="agrees", size=2, version="one", margin=2, top_id="peer"),
                                        text="verified"))
    return project


def test_queue_counts_and_human_overrides_are_reversible_without_model_labels(tmp_path):
    store = DesktopStateStore(tmp_path / "state.db")
    project = _supported_project(tmp_path)
    project["coverage"][2]["candidate_decision"] = dict(
        version="physical-contact-v3", status="review", reason="conflicting_pairs")
    store.commit_session_snapshot("one", [project])

    def page(which="pending", run="one"):
        return store.coverage_request("P", run, "load-result-coverage", decision_filter="candidate_" + which)

    def action(item, name, **extra):
        return store.coverage_request("P", "one", "set-coverage-decision", item_id=item, action=name, **extra)

    assert [x["item_id"] for x in page()["items"]] == ["q"]
    counts = page()["candidate_summary"]
    assert store.load_project_summary("P", "one")["candidate_summary"] == counts
    assert [counts[n] for n in ("total", "pending", "automatic", "human")] == [2, 1, 1, 0]
    assert counts["network"] == {"intervened": 1, "solved": 1, "manual": 0}
    auto, = page("automatic")["items"]
    assert not auto["decision"] and auto["candidate_decision"]["status"] == "automatic"
    assert not store.coverage_request("P", "one", "export-coverage-learning")["samples"]
    assert page("all")["reviewed_count"] == page("human")["total"] == 0
    action("w", "reject")
    assert page()["total"] == 2 and not page("automatic")["total"]
    detail = store.coverage_request("P", "one", "load-coverage-detail", item_id="p")
    assert detail["item"]["candidate_decision"]["reason"] == "human_conflict"
    action("w", "undo")
    assert page()["total"] == page("automatic")["total"] == 1
    action("p", "uncertain")
    assert page()["total"] == 2 and page()["candidate_summary"]["reasons"]["human_uncertain"] == 1
    action("p", "confirm", contact="uncertain")
    assert page()["total"] == 2 and store.load_project_summary("P", "one")["candidate_summary"]["pending"] == 2
    action("p", "confirm", contact="confirmed")
    assert page("human")["total"] == 1
    action("w", "reject")
    assert page()["total"] == 2 and page("human")["total"] == 0
    conflict = store.coverage_request("P", "one", "load-coverage-detail", item_id="p")["item"]
    assert conflict["decision"]["contact"] == "confirmed"
    assert conflict["candidate_decision"]["conflicting_items"][0]["item_id"] == "w"
    action("w", "undo")
    assert page("human")["total"] == 1
    action("p", "undo")
    assert page()["total"] == 1
    action("p", "reject")
    assert page("human")["total"] == 1 and page("automatic")["total"] == 0
    with sqlite3.connect(store.db_path) as conn:
        evidence = json.loads(conn.execute("SELECT evidence FROM coverage_reviews ORDER BY seq DESC").fetchone()[0])
        assert {"candidate_decision", "lead_trace", "label_ranking"}.isdisjoint(evidence["item"])
    next_run = _supported_project(tmp_path, "two")
    next_run["coverage"][0]["candidate_decision"]["lead"]["version"] = "two"
    store.commit_session_snapshot("two", [next_run])
    assert page("human", "two")["items"][0]["decision"]["action"] == "reject"
    store.commit_session_snapshot("three", [_supported_project(tmp_path, "three", "changed")])
    assert page("human", "three")["total"] == page("automatic", "three")["total"] == 0
    assert page("pending", "three")["items"][0]["candidate_decision"]["changed"] == ["来源图纸"]


def test_archived_evidence_and_choice_are_project_scoped_and_rechecked(tmp_path):
    store = DesktopStateStore(tmp_path / "ledger.db")

    def run(name, record="QD2", root=tmp_path):
        project = _supported_project(root, name, "old" if name == "one" else "new")
        p = project["coverage"][0]
        p["candidate_decision"].update(status="review", reason="conflicting_pairs")
        p["lead_trace"].update(status="review", comparison="conflict",
                               geometry=dict(wire_handles=["W"], terminals=[dict(identity="QD1")]),
                               cad=dict(terminals=[dict(identity=record)]))
        store.commit_session_snapshot(name, [project])
        return lambda command, **kw: store.coverage_request("P", name, command, **kw)

    call = run("one")
    call("set-coverage-decision", item_id="p", action="confirm", contact="confirmed")
    assert run("other", root=tmp_path / "another")("export-coverage-learning")["judgments"] == []
    call = run("two")
    export = call("export-coverage-learning")
    row, = export["judgments"]
    assert row["main_question"] and row["active"] and row["choice"]["contact"] == "confirmed"
    assert row["question"]["explanation"] == "图面走到 QD1，记录为 QD2。"
    snap = row["snapshot"]
    assert snap["local_geometry"]["wires"][0]["coordinates"] == [[5, 10], [8, 10]]
    assert snap["candidates"][0]["item_id"] == "w"
    assert snap["network"]["top_id"] == "peer"
    assert snap["drawing"]["terminals"][0]["identity"] == "QD1"
    assert snap["record"]["terminals"][0]["identity"] == "QD2"
    assert export["samples"] and "snapshot" not in json.dumps(export["samples"])
    call = run("three", record="QD3")
    page = call("load-result-coverage", decision_filter="candidate_pending")
    item, = page["items"]
    assert not item["decision"] and "原生记录已变化" in item["candidate_decision"]["explanation"]
    assert not call("export-coverage-learning")["samples"]
    call("set-coverage-decision", item_id="p", action="reject")
    call("set-coverage-decision", item_id="p", action="undo")
    export = run("four")("export-coverage-learning")
    assert not export["samples"] and not any(r["active"] for r in export["judgments"])
    assert [r["choice"]["action"] for r in export["judgments"]] == ["confirm", "reject", "undo"]


def test_model_disagreement_is_a_question_with_two_distinct_markers(tmp_path):
    store = DesktopStateStore(tmp_path / "conflict.db")
    project = _project(tmp_path)
    p = project["coverage"][0]
    p["candidate_decision"] = dict(version="physical-contact-v3", status="review", reason="model_conflict",
                                   lead=dict(suggestion="QD1", point=[8, 10]))
    p["lead_trace"] = dict(cad=dict(terminals=[dict(identity="QD2", point=[8, 20])]))
    store.commit_session_snapshot("one", [project])
    page = store.coverage_request("P", "one", "load-result-coverage", decision_filter="candidate_pending")
    item, = page["items"]
    assert item["candidate_decision"]["explanation"] == "模型指向 QD1，记录为 QD2。"
    preview = render_project_preview(project_id="P", run_id="one", output_dir=tmp_path,
                                     state_db_path=store.db_path, issue_id="coverage:p")
    for side in ("geometry", "cad"):
        assert f'data-side="{side}"' in preview["preview_svg"]


def test_review_schema_upgrades_existing_inventory_without_losing_rows(tmp_path):
    path = tmp_path / "old.db"
    store = DesktopStateStore(path)
    store.commit_session_snapshot("one", [_project(tmp_path)])
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE coverage_items DROP COLUMN replay")
    store = DesktopStateStore(path)
    assert store.coverage_request("P", "one", "load-result-coverage")["total"] == 4


def test_human_conflicts_use_the_chosen_wire_and_distinguish_object_from_contact(tmp_path):
    store = DesktopStateStore(tmp_path / "state.db")
    project = _supported_project(tmp_path)
    project["coverage"].append({**project["coverage"][1], "wire_id": "w2", "handle": "W2"})
    store.commit_session_snapshot("one", [project])

    def action(item, name, **extra):
        return store.coverage_request("P", "one", "set-coverage-decision", item_id=item, action=name, **extra)

    def pending():
        page = store.coverage_request("P", "one", "load-result-coverage", decision_filter="candidate_pending")
        return {i["item_id"]: i["candidate_decision"] for i in page["items"]}

    action("p", "confirm")
    action("w", "reject")
    assert "p" not in pending()
    action("p", "correct", alternative_id="w2", contact="confirmed")
    assert "p" not in pending()
    action("w2", "reject")
    assert pending()["p"]["conflicting_items"][0]["item_id"] == "w2"
    export = store.coverage_request("P", "one", "export-coverage-learning")
    assert export["contact_conflicts"][0]["wire_id"] == "w2"
    action("w2", "undo")
    assert "p" not in pending()
    action("w2", "correct", alternative_id="p", contact="rejected")
    assert pending()["p"]["reason"] == "human_conflict"
    action("w2", "correct", alternative_id="q", contact="rejected")
    assert "p" not in pending()


def test_old_snapshot_does_not_assume_candidates_are_resolved(tmp_path):
    store = DesktopStateStore(tmp_path / "state.db")
    store.commit_session_snapshot("one", [_project(tmp_path)])
    page = store.coverage_request("P", "one", "load-result-coverage", decision_filter="candidate_diagnostic")
    assert page["total"] == 2 and page["candidate_summary"]["automatic"] == 0
    assert page["candidate_summary"]["diagnostics"]["unknown"] == 2
    assert page["candidate_summary"]["pending"] == 0
    assert all(x["candidate_decision"]["reason"] == "trace_unavailable" for x in page["items"])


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


def test_problems_span_sheets_and_pagination_but_never_share_reviews(tmp_path):
    store = DesktopStateStore(tmp_path / "state.db")
    project = _project(tmp_path)
    for item in project["coverage"][::2]:
        item.update(definition="switch", pin_binding={"local_number": "1"},
                    candidate_decision={"version": "physical-contact-v3", "status": "review",
                                        "reason": "undeclared_branch"})
    port = project["coverage"][0]
    other = project["coverage"][2]
    other["sheet_id"] = "T"
    for name, reason, lead in [("x", "conflicting_pairs", {}), ("y", "route_reference_mismatch", {})]:
        project["coverage"].append(dict(port, port_id=name, wire_contacts=[{"wire_handle": name}], candidate_decision={
            "version": "physical-contact-v3", "reason": reason, "lead": lead, "status": "review"}))
    store.commit_session_snapshot("one", [project])

    def page(n):
        return store.coverage_request("P", "one", "load-result-coverage",
                                      decision_filter="candidate_pending", limit=1, offset=n)

    assert page(0)["items"][0]["item_id"] == "x"
    assert page(1)["items"][0]["item_id"] == "y"
    assert page(2)["problem_count"] == 3 and page(2)["group_sizes"] == [2]
    store.coverage_request("P", "one", "set-coverage-decision", item_id="p", action="reject")
    row, = page(2)["items"]
    assert row["item_id"] == "q" and row["decision"] is None
