import gzip
import hashlib
import json
import sqlite3

import ezdxf
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from dwg_audit.audit.prelabel_cad import Drawing, TERMPOINT
from dwg_audit.desktop.coverage_review import SCHEMA, replace_inventory
from dwg_audit.desktop.machine_prelabels import _validate, hint
from dwg_audit.desktop.sidecar_entry import _run_lightweight_command
from dwg_audit.desktop.state_store import DesktopStateStore
from dwg_audit.prelabel import IDENTITY, _check_independence, _review_order, build, reconcile
from dwg_audit.prelabel_schema import native_records, physical_sample_hash, review_views
from dwg_audit.report.physical_coverage import read_physical_coverage


def _rows(path):
    return list(map(json.loads, path.read_text(encoding="utf-8").splitlines()))


def test_physical_votes_exclude_derived_identity_but_human_reviews_include_it(tmp_path):
    task, _ = _fixture(tmp_path)
    rows = list(read_physical_coverage(tmp_path / "findings"))
    candidate = next(r for r in rows if r["kind"] == "port")
    original = task["evidence_hash"]
    assert physical_sample_hash(task["source_sha256"], candidate) == original
    candidate["pin_binding"] = {"local_number": "1", "peer": {"identity": "A3"}}
    candidate["label_ranking"] = {"model": "shadow", "agrees": False}
    assert physical_sample_hash(task["source_sha256"], candidate) == original
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    replace_inventory(conn, dict(run=dict(run_id="r", project_id="P"),
                                  source_hashes={"F": task["source_sha256"]}, coverage=rows))
    assert conn.execute("SELECT evidence_hash FROM coverage_items WHERE kind='port'").fetchone()[0] != original
    candidate["wire_contacts"][0]["wire_handle"] = "changed"
    assert physical_sample_hash(task["source_sha256"], candidate) != original


def _fixture(root, *, gap=0, far=True, competing=False, records=None):
    doc = ezdxf.new()
    doc.appids.add(TERMPOINT)
    block = doc.blocks.new("relay")
    marker = block.add_lwpolyline([(1, 0), (3, 0)], dxfattribs={"invisible": 1})
    marker.set_xdata(TERMPOINT, [(1000, "A")])
    msp = doc.modelspace()
    owner = msp.add_blockref("relay", (5, 10), dxfattribs={"rotation": 90, "xscale": 2}).dxf.handle
    if far:
        msp.add_blockref("relay", (13, 14))
    line = msp.add_line((5 + gap, 14), (15, 14), dxfattribs={"layer": "CONNECT"})
    msp.add_line((15, 13), (15, 16))
    dxf, dwg = root / "sheet.dxf", root / "sheet.dwg"
    doc.saveas(dxf)
    dwg.write_bytes(b"source")
    source = dict(file_id="F", path=str(dwg), sha256=hashlib.sha256(dwg.read_bytes()).hexdigest(),
                  dxf_path=str(dxf))
    scope = dict(project_id="P", file_id="F", sheet_id="S")
    contact = dict(file_id="F", sheet_id="S", wire_handle=line.dxf.handle, x=5 + gap, y=14)
    port = dict(**scope, kind="port", port_id="p", coverage_status="candidate",
                insert_handle=owner, definition="relay", instance_path=f"relay[{owner}]",
                coordinates=[[5, 14]], marker_handle="discovered:1", reason_codes=[],
                native_evidence={"marker_observed": False, "wire_id": None if competing else "w"},
                wire_contacts=[contact])
    wire = dict(**scope, kind="wire", wire_id="w", layer="CONNECT", handle=line.dxf.handle,
                coordinates=[[15, 14], [5 + gap, 14]], coverage_status="unknown")
    if competing:
        port.update(reason_codes=["TARGET_WIRE_AMBIGUOUS"], wire_contacts=[])
    if records:
        port["native_evidence"].update(records)
    findings = root / "findings"
    findings.mkdir()
    pq.write_table(pa.Table.from_pylist([source]), findings / "source_files.parquet")
    (findings / "findings.json").write_text(json.dumps({"project_id": "P"}))
    with gzip.open(findings / "physical_coverage.jsonl.gz", "wt", encoding="utf-8") as stream:
        for row in (port, wire):
            stream.write(json.dumps(row) + "\n")
    build([root], root / "blind", blind=True)
    task, = _rows(root / "blind" / "blind_tasks.jsonl")
    return task, port


def _reply(task, model):
    return {**{k: task[k] for k in IDENTITY}, "model": model, "reason": "observed", "confidence": 0.8,
            "port": "yes", "touch": "yes", "direct": "yes"}


def test_blind_export_reconciliation_and_desktop_identity(tmp_path):
    task, port = _fixture(tmp_path)
    assert not {"cad", "native_evidence", "responses", "suggestion", "reason_codes"} & task.keys()
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    replace_inventory(db, dict(run={"run_id": "r", "project_id": "P"}, coverage=[port],
                               source_hashes={"F": task["source_sha256"]}))
    assert db.execute("SELECT evidence_hash FROM coverage_items").fetchone()[0] == task["evidence_hash"]
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    terra, luna = _reply(task, "Terra"), _reply(task, "Luna")
    a.write_text(json.dumps(terra))
    b.write_text(json.dumps(luna))
    output = tmp_path / "machine"
    for _ in range(2):
        summary = build([tmp_path], output, terra=[a], luna=[b])
        assert summary["responses"] == {"terra": 1, "luna": 1}
        row, = _rows(output / "machine_prelabels.jsonl")
        assert row["responses"] == dict(terra=terra, luna=luna)
        assert row["suggestion"] == dict(port="yes", touch="yes", direct="yes")
        assert not row["flags"] and row["origin"] == "machine_proposal"
        assert all(row[k] is False for k in ("human_confirmed", "training_eligible",
                                             "audit_eligible", "electrical_union_eligible"))
        assert _rows(output / "review_queue.jsonl") == [row]
        assert db.execute("SELECT count(*) FROM coverage_reviews").fetchone() == (0,)
    luna["touch"] = "no"
    b.write_text(json.dumps(luna))
    build([tmp_path], output, terra=[a], luna=[b])
    conflict, = _rows(output / "machine_prelabels.jsonl")
    assert conflict["suggestion"] == dict(port="yes", touch="unknown", direct="unknown")
    assert {"touch_conflict", "touch_negative"} <= set(conflict["flags"])


def test_stale_foreign_duplicate_or_invalid_replies_fail_closed(tmp_path):
    task, _ = _fixture(tmp_path)
    path, out = tmp_path / "answer.jsonl", tmp_path / "out"
    response = _reply(task, "Terra")
    for field in (*IDENTITY, "direct", "confidence"):
        path.write_text(json.dumps({**response, field: "stale"}))
        with pytest.raises(ValueError):
            build([tmp_path], out, terra=[path])
    path.write_text(json.dumps(response))
    with pytest.raises(ValueError, match="duplicate"):
        build([tmp_path], out, terra=[path, path])
    with pytest.raises(ValueError, match="Model"):
        build([tmp_path], out, terra=[path], luna=[path])
    with pytest.raises(ValueError, match="Missing responses"):
        build([tmp_path], out, terra=[path], require_complete=True)
    (tmp_path / "sheet.dwg").write_bytes(b"changed")
    with pytest.raises(ValueError, match="DWG changed"):
        build([tmp_path], out)
    assert not out.exists()


def test_independent_versions_required_for_both_sources_and_dxf_changes(tmp_path):
    task, _ = _fixture(tmp_path)
    task["cad"] = Drawing(tmp_path / "sheet.dxf").verify(task)
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    terra, luna = _reply(task, "Terra"), _reply(task, "Luna")
    conflict = reconcile(task, terra, {**luna, "direct": "no"})
    assert "direct_conflict" in conflict["flags"]
    assert conflict["suggestion"] == dict(port="yes", touch="yes", direct="unknown")
    a.write_text(json.dumps(terra))
    for field in ("sample_version", "dxf_sha256"):
        incomplete = {k: v for k, v in luna.items() if k != field}
        for invalid in (incomplete, {**luna, field: "0" * 64}):
            b.write_text(json.dumps(invalid))
            with pytest.raises(ValueError, match=field):
                build([tmp_path], tmp_path / "out", terra=[a], luna=[b])
            with pytest.raises(ValueError, match=field):
                reconcile(task, terra, invalid)
    b.write_text(json.dumps(luna))
    with (tmp_path / "sheet.dxf").open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(ValueError, match="sample_version|dxf_sha256"):
        build([tmp_path], tmp_path / "out", terra=[a], luna=[b])


def test_whole_bundle_copy_detection_allows_individual_or_short_matching_answers():
    def sample(reason):
        row = dict(port="yes", touch="yes", direct="unknown", confidence=.84, reason=reason)
        return dict(project_id="P", responses=dict(terra=dict(row, model="Terra"), luna=dict(row, model="Luna")))

    long = sample("Unique terminal marker coordinates copied into both answers in full.")
    _check_independence([long])
    _check_independence([sample("seen"), sample("seen")])
    other = sample("A separate wire endpoint with a similarly detailed but independent explanation.")
    other["responses"]["luna"]["reason"] += " "
    with pytest.raises(ValueError, match="Identical"):
        _check_independence([long, other])
    other["responses"]["luna"]["reason"] += "Additional observation."
    _check_independence([long, other])


def test_native_records_presented_without_inferring_missing_connections():
    def record(pairs, links):
        return native_records({"native_evidence": {"pairs": pairs, "internal_links": links}})

    assert native_records({})["group"] == "unavailable"
    assert record([{"id": "pair", "status": "review"}], ["link"])["group"] == "paired"
    assert record([], ["link"])["group"] == "internal_only"
    none = record([], [])
    assert none["group"] == "neither"
    agreed = dict(project_id="P", port_id="p", flags=[], suggestion=dict(port="yes", touch="yes", direct="yes"))
    first = {**agreed, **review_views(agreed, none)}
    other = {**agreed, **review_views(agreed, record([], ["link"]))}
    assert _review_order(first) < _review_order(other)
    assert _review_order(first) < _review_order({**other, "flags": ["direct_conflict"]})


def test_boundaries_missing_or_competing_contacts_are_not_negatives(tmp_path):
    task, _ = _fixture(tmp_path, gap=0.004, far=False)
    drawing = Drawing(tmp_path / "sheet.dxf")
    cad = drawing.verify(task)
    assert cad["port"] == "yes" and cad["touch"] == cad["direct"] == "unknown"
    assert cad["marker_to_wire_distance"] == pytest.approx(0.004)
    assert cad["far_adjacent_lines"][0]["at_endpoint"] is False
    assert {"touch_tolerance_boundary", "no_native_far_marker"} <= set(cad["reasons"])
    assert drawing.verify({**task, "instance_path": "other"})["port"] == "unknown"
    for state in ("no_wire", "ambiguous_wire"):
        changed = drawing.verify({**task, "wire_state": state})
        assert changed["reasons"] == [state] and changed["touch"] == changed["direct"] == "unknown"
    proposal = reconcile({**task, "cad": cad}, _reply(task, "Terra"), None)
    assert "missing_luna" in proposal["flags"]
    assert set(proposal["suggestion"].values()) == {"unknown"}


def test_missing_dxf_and_ambiguous_candidates_remain_in_queue(tmp_path):
    task, _ = _fixture(tmp_path, competing=True)
    assert task["wire_id"] is task["wire_handle"] is None and task["wire_state"] == "ambiguous_wire"
    (tmp_path / "sheet.dxf").unlink()
    output = tmp_path / "machine"
    build([tmp_path], output)
    row, = _rows(output / "review_queue.jsonl")
    assert "missing_dxf" in row["flags"] and row["sample_version"] != task["sample_version"]
    assert set(row["suggestion"].values()) == {"unknown"}
    with pytest.raises(ValueError, match="unique wire"):
        reconcile({**task, "cad": row["cad"]}, _reply(task, "Terra"), None)


def test_final_review_requires_history_bound_wire_and_current_reason(tmp_path):
    task, _ = _fixture(tmp_path, far=False)
    task["cad"] = Drawing(tmp_path / "sheet.dxf").verify(task)
    review = dict(previous_direct="no", previous_reason="looked adjacent", source="DXF",
                  final_direct="unknown", wire_handle=task["wire_handle"])
    terra = dict(_reply(task, "Terra"), reason="measured gap", direct="unknown", final_review=review,
                 round1_direct="no", round2_direct="no", round2_reason="old observation")
    luna = dict(_reply(task, "Luna"), initial_answer={"direct": "no"}, final_review=review,
                reason="no contact established", direct="unknown")
    result = reconcile(task, terra, luna)
    _validate(result)
    assert hint(result, detail=True)["responses"]["terra"]["reason"] == "measured gap"
    assert result["responses"]["terra"]["round2_reason"] == "old observation"
    for key, value in (("wire_handle", "wrong"), ("previous_reason", " "), ("previous_direct", "unknown"),
                       ("source", None), ("final_direct", "yes")):
        with pytest.raises(ValueError, match="Final review"):
            reconcile(task, {**terra, "final_review": {**review, key: value}}, luna)
    for key in ("round2_direct", "final_review", "reason"):
        with pytest.raises(ValueError):
            reconcile(task, {k: v for k, v in terra.items() if k != key}, luna)
    with pytest.raises(ValueError, match="Final review"):
        reconcile(task, terra, {**luna, "initial_answer": {"direct": "yes"}})


def test_invalid_model_or_cad_payloads_and_current_round_presentation(tmp_path):
    task, _ = _fixture(tmp_path)
    task["cad"] = Drawing(tmp_path / "sheet.dxf").verify(task)
    terra = dict(_reply(task, "Terra"), reason="earlier unknown", round1_direct="unknown",
                 round2_direct="yes", round2_reason="observed at np.float64(1.25)")
    row = reconcile(task, terra, _reply(task, "gpt-6-luna"))
    _validate(row)
    assert hint(row, detail=True)["responses"]["terra"]["reason"] == "observed at 1.25"
    assert row["responses"]["terra"]["reason"] == "earlier unknown"
    for key, value in (("confidence", True), ("confidence", float("nan")), ("confidence", 1.5),
                       ("model", []), ("model", "Luna"), ("reason", {}), ("reason", " ")):
        invalid = {**row["responses"], "terra": {**terra, key: value}}
        with pytest.raises(ValueError):
            _validate({**row, "responses": invalid})
    for key, value in (("reasons", "unexpected"), ("reasons", [{}]), ("near_markers", [None]),
                       ("far_markers", []), ("far", [0]), ("far_adjacent_lines", [True]),
                       ("marker_distance", -1), ("distance", "0"), ("line", [])):
        with pytest.raises(ValueError):
            _validate({**row, "cad": {**row["cad"], key: value}})
    for key, value in (("cad", None), ("human_confirmed", True), ("responses", {}), ("flags", ["fake"])):
        with pytest.raises(ValueError):
            _validate({**row, key: value})


@pytest.mark.parametrize("records,counts", [
    (None, (0, 0)),
    (dict(pairs=[], internal_links=[]), (1, 0)),
    (dict(pairs=[], internal_links=[], port_number=None), (1, 1)),
    (dict(pairs=[], internal_links=[], port_number="1"), (1, 0)),
    (dict(pairs=[], internal_links=["link"], port_number=None), (0, 0)),
    (dict(pairs=[{"id": "p1"}], internal_links=[], port_number=None), (0, 0)),
])
def test_desktop_portable_filters_and_reviews_are_independent(tmp_path, monkeypatch, capsys, records, counts):
    monkeypatch.delenv("DWG_AUDIT_MACHINE_PRELABELS", raising=False)
    task, _ = _fixture(tmp_path, records=records)
    db, output = tmp_path / "desktop.db", tmp_path / "results"
    store = DesktopStateStore(db)
    project = {
        "run": dict(run_id="r", session_id="r", project_id="P", project_name="demo", input_root=str(tmp_path),
                    artifact_dir="", status="completed", sheet_count=1, issue_count=0, pair_count=0, metadata={}),
        "project_root": str(tmp_path), "source_hashes": {"F": task["source_sha256"]}, "issues": [],
        "pages": [dict(project_id="P", sheet_id="S", file_id="F")], "geometries": [],
        "coverage": list(read_physical_coverage(tmp_path / "findings")),
    }
    port = next(r for r in project["coverage"] if r["kind"] == "port")
    port["label_ranking"] = {"status": "ranked", "agrees": False, "model": "trial-only"}
    port["pin_binding"] = {"contact_role": {"role": "fixed_contact"}}
    store.commit_session_snapshot("r", [project])
    a, b = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a.write_text(json.dumps(_reply(task, "Terra")))
    b.write_text(json.dumps({**_reply(task, "Luna"), "touch": "no"}))
    build([tmp_path], output, terra=[a], luna=[b])
    portable = output / "portable" / "machine_prelabels.jsonl"
    assert "dxf_path" not in portable.read_text(encoding="utf-8")

    def call(command, *args):
        assert _run_lightweight_command([command, "--state-db", str(db), "--project-id", "P",
                                         "--run-id", "r", "--machine-prelabels", str(portable), *args])
        return json.loads(capsys.readouterr().out)

    def page(name="machine_pending"):
        return call("load-result-coverage", "--decision-filter", name)

    assert page()["machine_summary"]["conflict"] == 1
    assert page("ranker_difference")["total"] == page("contact_role")["total"] == 1
    assert page("machine_agreed")["total"] == 0
    item, = page("machine_conflict")["items"]
    assert item["machine_prelabel"]["category"] == "conflict" and item["decision"] is None
    assert "responses" not in item["machine_prelabel"]
    detail = call("load-coverage-detail", "--item-id", "p")
    assert detail["item"]["machine_prelabel"]["responses"]["terra"]["model"] == "Terra"
    assert call("export-coverage-learning")["counts"]["events"] == 0
    b.write_text(json.dumps(_reply(task, "Luna")))
    build([tmp_path], output, terra=[a], luna=[b])
    label, = _rows(portable)
    label.update(native_records={"group": "neither"}, unanimous_without_records=True, unassigned_number=True)
    portable.write_text(json.dumps(label))
    for action, remaining in [("uncertain", 1), ("confirm", 0), ("undo", 1)]:
        call("set-coverage-decision", "--item-id", "p", "--action", action)
        assert page()["total"] == remaining
        for name, count in zip(("unanimous_without_records", "unassigned_number"), counts):
            result = page("machine_" + name)
            assert result["total"] == result["machine_summary"][name] == count * remaining
            assert result["machine_summary"]["agreed"] == remaining
        assert "machine_prelabel" not in json.dumps(call("export-coverage-learning"))
        assert "trial-only" not in json.dumps(call("export-coverage-learning"))
    local = tmp_path / portable.name
    label, = _rows(portable)
    for field in ("evidence_hash", "instance_path", "wire_id", "source_sha256", "sample_version"):
        value = "0" * 64 if field.endswith(("hash", "sha256", "version")) else "wrong"
        replies = {source: {**reply, field: value} for source, reply in label["responses"].items()}
        local.write_text(json.dumps({**label, field: value, "responses": replies}))
        assert page()["machine_summary"]["stale"] == 1
    local.write_text("invalid json")
    assert page()["machine_summary"]["status"] == "invalid"
    assert page("all")["total"] == 2
    local.unlink()
    portable.unlink()
    assert page()["machine_summary"]["status"] == "missing"
