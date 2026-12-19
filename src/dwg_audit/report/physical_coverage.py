from __future__ import annotations

import gzip
import json

from dwg_audit.audit.physical_coverage import build_physical_coverage
from dwg_audit.candidate_decision import assess_candidates


DETAILS_NAME = "physical_coverage.jsonl.gz"


def write_physical_coverage(artifacts, findings_dir, *, sw_audit, config, page_classifications, event_sink=None):
    cross_page, device_internal = sw_audit if sw_audit is not None else (None, None)
    coverage = build_physical_coverage(
        artifacts, config=config, page_classifications=page_classifications,
        cross_page=cross_page, device_internal=device_internal,
    )
    # Prepare local recommendations only. A completed project audit and
    # current human decisions are checked when opening the desktop queue.
    project_id = coverage.summary["project_id"]
    if event_sink is not None:
        event_sink.emit("ranker_started", project_id=project_id)
    checks = assess_candidates(artifacts, coverage)
    ranking = dict(status="complete" if checks["ranked"] else "no_candidates", lead_checks=checks,
                   ranked=checks["ranked"], elapsed_ms=checks["elapsed_ms"], audit_eligible=False)
    coverage.summary["neural_ranker"] = ranking
    if event_sink is not None:
        event_sink.emit("ranker_finished", project_id=project_id, summary=ranking)
    with gzip.open(findings_dir / DETAILS_NAME, "wt", encoding="utf-8", compresslevel=3) as stream:
        for kind, rows in (("port", coverage.ports), ("wire", coverage.wires), ("network", coverage.networks)):
            for row in rows:
                stream.write(json.dumps({"kind": kind, "project_id": coverage.summary["project_id"], **row},
                                        ensure_ascii=False, separators=(",", ":")) + "\n")
    return coverage.summary


def read_physical_coverage(findings_dir, *, kind=None, sheet=None, status=None, reference=None):
    with gzip.open(findings_dir / DETAILS_NAME, "rt", encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            if kind and row["kind"] != kind:
                continue
            if sheet and row["sheet_id"] != sheet:
                continue
            if status and row.get("coverage_status") != status:
                continue
            if reference and reference not in (
                row.get("port_id"), row.get("wire_id"), row.get("network_id"), row.get("handle"),
                row.get("marker_handle"), row.get("insert_handle"), row.get("line_group_id"),
                *row.get("producer_ids", ()), *row.get("line_group_ids", ()),
            ):
                continue
            yield row
