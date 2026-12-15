from dataclasses import replace

from typer.testing import CliRunner

from dwg_audit.audit.physical_coverage import build_physical_coverage
from dwg_audit.cli import app
from dwg_audit.domain.models import LineEntity, LineGroup, Pair, SwPort
from dwg_audit.extract.superworks_semantics import SuperworksData
from dwg_audit.report.artifacts import write_project_artifacts
from dwg_audit.utils.config import DEFAULT_CONFIG
from tests.unit.test_coverage import _artifacts


def _wire(line_id, handle, y, *, file_id="F1", sheet_id="S1"):
    return LineEntity(line_id, sheet_id, file_id, handle, "LINE", "WIRE", 10, y, 20, y,
                      10, 0, 10, y, 20, y, dxf_visible=True)


def _port(record_id, owner, marker, wire=None, *, y=10, file_id="F1", sheet_id="S1", reserve=False):
    return SwPort(record_id, sheet_id, file_id, instance_path=owner, marker_handle=marker,
                  start_x=10, start_y=y, end_x=9, end_y=y, endpoint_identity="same-label",
                  pin={"resolved": True, "normalized": "备用"} if reserve else {},
                  wire_contacts=[{"wire_handle": wire, "wire_side": 0, "x": 10, "y": y}] if wire else [])


def _group(id, wire):
    return LineGroup(id, wire.sheet_id, wire.file_id, wire.start_x, wire.start_y, wire.end_x, wire.end_y,
                     10, 1.0, [wire.line_id])


def test_scoped_physical_rows_distinguish_production_local_audit_unknown_and_reserve():
    artifacts = _artifacts(texts=[])
    artifacts.scan.pages.append(replace(artifacts.scan.pages[0], sheet_id="S2", file_id="F2"))
    done, gap, local, audit, unknown = (_wire(f"L{i}", f"A{i}", 10 * i) for i in range(1, 6))
    other_file = _wire("other", "A1", 10, file_id="F2", sheet_id="S2")
    artifacts.lines = [done, gap, local, audit, unknown, other_file]
    artifacts.line_groups = [_group(f"G{index}", line) for index, line in enumerate(artifacts.lines)]
    native = [_port(f"P{i}", f"/I{i}", "M1", f"A{i}", y=10 * i) for i in range(1, 5)]
    native.append(_port("P6", "/I6", "M1", reserve=True))
    native.append(_port("P7", "/I7", "M1"))
    native.append(_port("other", "/I1", "M1", "A1", file_id="F2", sheet_id="S2"))
    artifacts.superworks = SuperworksData(ports=native, resolution_observations=[{
        "record_id": "gap-evidence", "file_id": "F1", "sheet_id": "S1", "source_handles": ["A2"],
        "state": "INCOMPLETE", "reason_codes": ["endpoint_identity_missing"], "left": {"port_ids": ["P2"]},
    }])
    artifacts.pairs = [
        Pair("resolved", "G0", "S1", "F1", None, "same-label", "peer", 1., "pass", "fixture",
             evidence={"superworks": {"left": {"port_ids": ["P1"], "value": "same-label"}}}),
        Pair("local", "G2", "S1", "F1", None, "same-label", "peer", 1., "pass", "fixture",
             evidence={"global_identity_eligible": False,
                       "superworks": {"left": {"port_ids": ["P3"], "value": "same-label"}}}),
    ]
    device_internal = {"links": [{"link_id": "I", "port_id": "P4", "file_id": "F1", "sheet_id": "S1",
                                  "wire_handle": "A4"}]}

    result = build_physical_coverage(artifacts, device_internal=device_internal)
    ports = {row["producer_ids"][0]: row for row in result.ports}
    wires = {row["line_id"]: row for row in result.wires}

    assert {port: row["coverage_status"] for port, row in ports.items()} == {
        "P1": "project_relation", "P2": "connected_unresolved", "P3": "local_only", "P4": "audit_only",
        "P6": "explicit_reserve", "P7": "unknown", "other": "connected_unresolved",
    }
    assert ports["P2"]["wire_contacts"][0]["wire_id"] == wires["L2"]["wire_id"]
    assert "endpoint_identity_missing" in ports["P2"]["reason_codes"]
    assert wires["L2"]["observations"][0]["id"] == "gap-evidence"
    assert wires["L5"]["coverage_status"] == "unknown"
    assert wires["L1"]["wire_id"] != wires["other"]["wire_id"]
    assert wires["L1"]["port_ids"] == [ports["P1"]["port_id"]]
    assert wires["other"]["port_ids"] == [ports["other"]["port_id"]]
    assert result.summary["ports"]["eligible_observed"] == 5
    assert result.summary["wires"]["eligible_observed"] == 5
    assert result.summary["ground_truth_recall"] is None
    assert all(network["electrical_union_eligible"] is False for network in result.networks)
    assert [pair.status for pair in artifacts.pairs] == ["pass", "pass"]


def test_production_coverage_can_be_queried_through_cli(tmp_path):
    artifacts = _artifacts(texts=[])
    artifacts.lines = [_wire("L1", "A1", 10)]
    artifacts.line_groups = [_group("G", artifacts.lines[0])]
    artifacts.superworks = SuperworksData(ports=[_port("P", "/I", "M", "A1")])
    project = write_project_artifacts(artifacts, tmp_path, config=DEFAULT_CONFIG)
    questions = CliRunner()

    summary = questions.invoke(app, ["inspect-physical-coverage", "--project", str(project)])
    assert summary.exit_code == 0, summary.exception
    assert '"ground_truth_recall": null' in summary.stdout
    rows = questions.invoke(app, ["inspect-physical-coverage", "--project", str(project),
                                  "--kind", "wire", "--status", "connected_unresolved", "--reference", "A1"])
    assert rows.exit_code == 0, rows.exception
    assert '"handle": "A1"' in rows.stdout
    assert '"kind": "port"' not in rows.stdout
    network = questions.invoke(app, ["inspect-physical-coverage", "--project", str(project),
                                     "--kind", "network", "--reference", "G"])
    assert network.exit_code == 0, network.exception
    assert '"kind": "network"' in network.stdout


def test_verified_wire_contact_counts_on_non_wire_audit_route():
    artifacts = _artifacts(texts=[])
    artifacts.scan.pages[0].route_target = "TableExtractor"
    artifacts.lines = [_wire("L1", "A1", 10), _wire("L2", "A2", 20)]
    artifacts.superworks = SuperworksData(ports=[_port("P", "/I", "M", "A1")])

    result = build_physical_coverage(artifacts)

    assert result.summary["wires"]["eligible_observed"] == 1
    assert [(wire["line_id"], wire["coverage_status"]) for wire in result.wires] == [
        ("L1", "connected_unresolved"),
    ]
