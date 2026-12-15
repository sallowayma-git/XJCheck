from __future__ import annotations

import json
from pathlib import Path
from shutil import copy2
from typing import Any

import pandas as pd

from dwg_audit.audit import build_issues
from dwg_audit.audit.data_quality import build_incomplete_extraction_issues
from dwg_audit.audit.wire_topology import build_topology_shadow_report
from dwg_audit.audit.wire_topology import render_topology_shadow_report_markdown
from dwg_audit.domain.models import LineGroup
from dwg_audit.domain.models import Pair
from dwg_audit.domain.models import SheetRecord
from dwg_audit.domain.models import TerminalCandidate
from dwg_audit.report.artifacts import _issue_frame
from dwg_audit.report.artifacts import _build_issue_witness_frame
from dwg_audit.report.artifacts import _dict_rows_frame
from dwg_audit.report.artifacts import export_existing_reports
from dwg_audit.report.artifacts import load_report_frames
from dwg_audit.audit.audit_v2 import build_audit_v2_issue_clusters
from dwg_audit.audit.audit_v2 import summarize_audit_v2
from dwg_audit.audit.issue_triage import split_issue_layers
from dwg_audit.audit.failure_queue import build_failure_queue
from dwg_audit.audit.failure_queue import summarize_failure_queue
from dwg_audit.audit.series_chains import build_terminal_series_chains
from dwg_audit.audit.series_chains import summarize_terminal_series_chains
from dwg_audit.services.issue_diagnostics import write_issue_root_cause_audit
from dwg_audit.utils.config import resolve_report_formats
from dwg_audit.utils.config import resolve_runtime_profile


_AUDIT_COPY_NAMES = (
    "issues.parquet",
    "issues.json",
    "issue_root_cause_audit.json",
    "issue_root_cause_audit.md",
    "audit_report.md",
    "audit_report.html",
    "issues.xlsx",
    "topology_shadow_report.json",
    "topology_shadow_report.md",
    "issue_witnesses_v2.parquet",
    "issue_witness_summary.json",
    "audit_v2_issue_clusters.parquet",
    "audit_v2_summary.json",
    "failure_queue.parquet",
    "failure_queue_summary.json",
    "series_chains.json",
    "runtime_profile.json",
    "sw_recognition_diagnostics.parquet",
    "sw_recognition_gate.json",
    "recognition_gap_diagnostics.jsonl",
    "recognition_gap_diagnostic_summary.json",
)

_CORE_FRAME_NAMES = (
    "pages",
    "texts",
    "lines",
    "line_groups",
    "terminal_candidates",
    "pairs",
    "sw_resolution_observations",
    "sw_ports",
    "sw_connect_dots",
    "sw_port_coverage",
    "sw_device_internal_links",
    "sw_cross_page_candidates",
    "sw_wire_routes",
)

_DIAGNOSTIC_AUDIT_NAMES = (
    "issue_root_cause_audit.json",
    "issue_root_cause_audit.md",
    "topology_shadow_report.json",
    "topology_shadow_report.md",
    "issue_witnesses_v2.parquet",
    "issue_witness_summary.json",
    "audit_v2_issue_clusters.parquet",
    "audit_v2_summary.json",
    "failure_queue.parquet",
    "failure_queue_summary.json",
)

_REPORT_FILES_BY_FORMAT = {
    "md": "audit_report.md",
    "html": "audit_report.html",
    "xlsx": "issues.xlsx",
}


def _prune_profile_artifacts(audit_dir: Path, profile: str, formats: list[str]) -> None:
    names = set(_DIAGNOSTIC_AUDIT_NAMES) if profile == "production" else set()
    names.update(
        filename
        for format_name, filename in _REPORT_FILES_BY_FORMAT.items()
        if format_name not in formats
    )
    for name in names:
        path = audit_dir / name
        if path.is_file():
            path.unlink()


def _finalize_rerun(
    project_dir: Path,
    audit_dir: Path,
    output_dir: Path | None,
    *,
    profile: str,
    report_formats: list[str],
    event_sink: Any = None,
    issue_count: int,
    diagnostic_count: int,
    coverage_ratio: float | None,
) -> Path:
    _prune_profile_artifacts(audit_dir, profile, report_formats)
    (audit_dir / "runtime_profile.json").write_text(
        json.dumps(
            {
                "run_profile": profile,
                "report_formats": report_formats,
                "diagnostics_status": (
                    "not_generated_for_profile" if profile == "production" else "generated"
                ),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if profile == "regression":
        # Preserve the historical low-level call shape for callers that replace
        # the exporter in tests or integrations; regression always means all formats.
        export_existing_reports(project_dir)
    else:
        export_existing_reports(project_dir, formats=report_formats)
    if event_sink is not None:
        event_sink.emit(
            "audit_finished",
            project_dir=str(project_dir),
            audit_dir=str(audit_dir),
            issue_count=issue_count,
            diagnostic_count=diagnostic_count,
            coverage_ratio=coverage_ratio,
            run_profile=profile,
        )

    if output_dir is not None and output_dir.resolve() != audit_dir.resolve():
        output_dir.mkdir(parents=True, exist_ok=True)
        for name in _AUDIT_COPY_NAMES:
            source = audit_dir / name
            target = output_dir / name
            if source.is_file():
                copy2(source, target)
            elif target.is_file():
                target.unlink()
        return output_dir
    return audit_dir


def rerun_audit_from_findings(
    project_dir: Path,
    config: dict,
    output_dir: Path | None = None,
    *,
    event_sink = None,
) -> Path:
    profile = resolve_runtime_profile(config)
    report_formats = resolve_report_formats(config, profile=profile)
    if profile == "production":
        frames = load_report_frames(project_dir, names=_CORE_FRAME_NAMES)
    else:
        # Keep the historical no-keyword call for diagnostic/regression callers.
        frames = load_report_frames(project_dir)
    pages = [_sheet_record(row) for _, row in frames.get("pages", pd.DataFrame()).iterrows()]
    line_groups = [_line_group(row) for _, row in frames.get("line_groups", pd.DataFrame()).iterrows()]
    pairs = [_pair(row) for _, row in frames.get("pairs", pd.DataFrame()).iterrows()]
    terminal_candidates = [
        _terminal_candidate(row)
        for _, row in frames.get("terminal_candidates", pd.DataFrame()).iterrows()
    ]

    reference_candidates = frames.get("sw_cross_page_candidates", pd.DataFrame()).to_dict("records")
    reference_inputs = {"cross_page_reference_candidates": reference_candidates} if reference_candidates else {}
    route_frame = frames.get("sw_wire_routes", pd.DataFrame())
    if not route_frame.empty:
        from dwg_audit.audit.native_branch_nets import NativeBranchNetEvidence

        loggen_routes = route_frame[route_frame["source_kind"] == "LOGGEN"]
        if (loggen_routes["end_count"] >= 3).any():
            reference_inputs["native_branch_nets"] = NativeBranchNetEvidence(
                *(_frame_records(frames.get(name, pd.DataFrame())) for name in ("lines", "sw_ports", "sw_connect_dots")),
                _frame_records(loggen_routes), line_groups,
                pointers=_frame_records(route_frame[route_frame["source_kind"] == "PCL"]),
            )
    issues = build_issues(pairs, line_groups, pages, config, terminal_candidates=terminal_candidates, **reference_inputs)
    from dwg_audit.audit.recognition_coordinator import resolve_recognition_gaps
    observations = frames.get("sw_resolution_observations", pd.DataFrame()).to_dict("records")
    for item in observations:
        for name, value in item.items():
            if isinstance(value, float) and pd.isna(value):
                item[name] = None
        for name in ("left", "right", "reason_codes", "source_handles", "coords", "end_geometry"):
            value = item.get(name)
            item[name] = json.loads(value) if isinstance(value, str) and value else None
    gap = resolve_recognition_gaps(
        observations, pairs, pages, issues, facts=_gap_facts(project_dir, frames, line_groups))
    all_issues = [*issues, *gap.issues]
    all_issues.extend(build_incomplete_extraction_issues(project_dir, all_issues, pages))
    issues, diagnostic_issues = split_issue_layers(all_issues)
    _write_gap_diagnostics(project_dir / "audit", gap, diagnostic_issues)
    coverage_ratio = _coverage_ratio(project_dir)
    if event_sink is not None:
        event_sink.emit(
            "progress",
            stage="audit",
            project_dir=str(project_dir),
            pair_count=len(pairs),
            issue_count=len(issues),
            diagnostic_count=len(diagnostic_issues),
            coverage_ratio=coverage_ratio,
        )
        for issue in issues:
            evidence = issue.evidence or {}
            event_sink.emit(
                "issue_found",
                project_dir=str(project_dir),
                issue_id=issue.issue_id,
                rule_id=issue.rule_id,
                issue_type=issue.issue_type or issue.rule_id,
                severity=issue.severity,
                title=issue.title or issue.message,
                filename=evidence.get("filename") or issue.filename,
                sheet_no=evidence.get("sheet_no") or issue.sheet_no,
                sheet_title=evidence.get("sheet_title"),
                left_value=issue.left_value,
                right_value=issue.right_value,
                confidence=issue.confidence,
                one_to_many_classification=evidence.get("one_to_many_classification"),
                handling_class=evidence.get("handling_class"),
                line_start=evidence.get("line_start"),
                line_end=evidence.get("line_end"),
            )
    audit_dir = project_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)

    if profile == "production":
        issues_frame = _issue_frame(issues)
        audit_dir.mkdir(parents=True, exist_ok=True)
        issues_frame.to_parquet(audit_dir / "issues.parquet", index=False)
        issues_frame.to_json(
            audit_dir / "issues.json",
            orient="records",
            force_ascii=False,
            indent=2,
        )
    else:
        issues_frame = write_issue_root_cause_audit(project_dir, frames, _issue_frame(issues))
    series_chains = build_terminal_series_chains(
        pairs,
        high_confidence_threshold=float(
            config.get("confidence", {}).get("high_threshold", 0.92)
        ),
    )
    (audit_dir / "series_chains.json").write_text(
        json.dumps(
            {
                **summarize_terminal_series_chains(series_chains),
                "chains": series_chains,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if profile != "production":
        issue_witnesses, issue_witness_summary = _build_issue_witness_frame(
            project_dir, issues_frame
        )
        issue_witnesses.to_parquet(audit_dir / "issue_witnesses_v2.parquet", index=False)
        (audit_dir / "issue_witness_summary.json").write_text(
            json.dumps(issue_witness_summary, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    if profile == "production":
        return _finalize_rerun(
            project_dir,
            audit_dir,
            output_dir,
            profile=profile,
            report_formats=report_formats,
            event_sink=event_sink,
            issue_count=len(issues),
            diagnostic_count=len(diagnostic_issues),
            coverage_ratio=coverage_ratio,
        )

    # Phase 120: Audit V2 clusters + Failure Queue (shadow; legacy issues retained).
    findings_dir = project_dir / "findings"

    def _read_json_safe(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _parquet_count(path: Path) -> int:
        if not path.is_file():
            return 0
        try:
            return int(len(pd.read_parquet(path)))
        except Exception:
            return 0

    project_graph_summary = _read_json_safe(findings_dir / "project_graph_summary.json")
    engine_comparison = _read_json_safe(findings_dir / "engine_comparison_v1.json")
    constraint_summary = _read_json_safe(findings_dir / "constraint_resolution_summary.json")
    scope_summary = _read_json_safe(findings_dir / "scope_resolution_summary.json")
    findings_payload = _read_json_safe(findings_dir / "findings.json")
    extraction_gate = _read_json_safe(project_dir / "extraction_completeness.json")
    equivalence = None
    equivalence_path = findings_dir / "legacy_pair_network_equivalence.parquet"
    if equivalence_path.is_file():
        try:
            equivalence = pd.read_parquet(equivalence_path)
        except Exception:
            equivalence = None
    endpoint_identities = None
    endpoint_path = findings_dir / "endpoint_identities_v1.parquet"
    if endpoint_path.is_file():
        try:
            endpoint_identities = pd.read_parquet(endpoint_path)
        except Exception:
            endpoint_identities = None

    audit_v2_clusters = build_audit_v2_issue_clusters(
        all_issues,
        equivalence=equivalence,
        endpoint_identities=endpoint_identities,
    )
    for cluster in audit_v2_clusters:
        cluster.setdefault("issue_count", len(cluster.get("issue_ids") or []))
        cluster.setdefault("schema_version", "audit-v2-cluster-v1")
    audit_v2_summary = {
        **summarize_audit_v2(audit_v2_clusters, all_issues),
        "legacy_issue_stream_retained": True,
    }
    cross_page_candidate_count = _parquet_count(
        findings_dir / "cross_page_endpoint_candidates_v1.parquet"
    )
    if not cross_page_candidate_count and project_graph_summary:
        cross_page_candidate_count = int(
            ((project_graph_summary.get("edge_counts") or {}).get("cross_page_candidates"))
            or 0
        )
    failure_items = build_failure_queue(
        extraction_gate=extraction_gate or None,
        scope_summary=scope_summary or None,
        constraint_summary=constraint_summary or None,
        page_capability_matrix=findings_payload.get("page_capability_matrix"),
        audit_v2_summary=audit_v2_summary,
        engine_comparison=engine_comparison or None,
        open_endpoint_count=_parquet_count(findings_dir / "network_open_endpoints_v2.parquet"),
        cross_page_candidate_count=cross_page_candidate_count,
        project_graph_summary=project_graph_summary or None,
        project_id=str(findings_payload.get("project_id") or project_dir.name),
    )
    for item in failure_items:
        item.setdefault("schema_version", "failure-queue-v1")
    failure_summary = summarize_failure_queue(failure_items)
    failure_summary = {
        **failure_summary,
        "item_count": int(failure_summary.get("failure_count", len(failure_items))),
    }
    audit_v2_columns = (
        "cluster_id",
        "schema_version",
        "algorithm_version",
        "rule_id",
        "sheet_id",
        "severity_max",
        "issue_ids",
        "pair_ids",
        "issue_count",
        "root_kind",
        "witness_status",
        "message_summary",
    )
    failure_columns = (
        "failure_id",
        "schema_version",
        "algorithm_version",
        "category",
        "severity",
        "state",
        "page_or_project",
        "message",
        "suggested_routing",
        "evidence_ref",
    )
    _dict_rows_frame(audit_v2_clusters, audit_v2_columns).to_parquet(
        audit_dir / "audit_v2_issue_clusters.parquet", index=False
    )
    (audit_dir / "audit_v2_summary.json").write_text(
        json.dumps(audit_v2_summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _dict_rows_frame(failure_items, failure_columns).to_parquet(
        audit_dir / "failure_queue.parquet", index=False
    )
    (audit_dir / "failure_queue_summary.json").write_text(
        json.dumps(failure_summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    topology_shadow_payload = build_topology_shadow_report(
        issues_frame=issues_frame,
        pairs_frame=frames.get("pairs", pd.DataFrame()),
        line_groups_frame=frames.get("line_groups", pd.DataFrame()),
        wire_networks_frame=frames.get("wire_networks", pd.DataFrame()),
        wire_junctions_frame=frames.get("wire_junctions", pd.DataFrame()),
        text_assignments_frame=frames.get("text_assignments", pd.DataFrame()),
        config=config,
    )
    (audit_dir / "topology_shadow_report.json").write_text(
        json.dumps(topology_shadow_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (audit_dir / "topology_shadow_report.md").write_text(
        render_topology_shadow_report_markdown(topology_shadow_payload),
        encoding="utf-8",
    )
    return _finalize_rerun(
        project_dir,
        audit_dir,
        output_dir,
        profile=profile,
        report_formats=report_formats,
        event_sink=event_sink,
        issue_count=len(issues),
        diagnostic_count=len(diagnostic_issues),
        coverage_ratio=coverage_ratio,
    )


def _frame_records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    return [
        {name: (None if isinstance(value, float) and pd.isna(value) else value) for name, value in row.items()}
        for row in frame.to_dict("records")
    ]


def _gap_facts(project_dir: Path, frames: dict[str, pd.DataFrame], line_groups: list[LineGroup]):
    """GAP-COORD facts for the R-RECOGNITION-GAP gate. A fact family is None when its artifact is absent."""
    from dwg_audit.audit.recognition_coordinator import GapFacts
    from dwg_audit.audit.superworks_device_internal import device_internal_wire_index
    from dwg_audit.audit.superworks_wire_walk import FRAME_LABEL_GAP, rectangles

    findings = project_dir / "findings"
    internal_wires = None
    if (findings / "sw_device_internal_links.parquet").is_file():
        internal_wires = device_internal_wire_index(
            _frame_records(frames.get("sw_device_internal_links", pd.DataFrame())))
    continuity_ports = None
    if (findings / "sw_port_coverage.parquet").is_file():
        continuity_ports = frozenset(
            str(row["port_id"]) for row in _frame_records(frames.get("sw_port_coverage", pd.DataFrame()))
            if _json_list(row.get("continuity_link_ids"))
        )
    line_geometry = {
        (group.file_id, group.sheet_id, group.line_group_id): ((group.start_x, group.start_y), (group.end_x, group.end_y))
        for group in line_groups
    }
    frame_artifacts_available = all((findings / f"{name}.parquet").is_file()
                                    for name in ("lines", "texts", "sw_connect_dots", "sw_ports"))
    frame_boundaries = None
    frame_connect_dots = None
    frame_port_labels = None
    if frame_artifacts_available:
        segments_by_sheet: dict[tuple[str, str], list[tuple[float, float, float, float]]] = {}
        for row in _frame_records(frames.get("lines", pd.DataFrame())):
            if row.get("source_block_name") not in (None, ""):
                continue
            coords = [row.get(name) for name in ("start_x", "start_y", "end_x", "end_y")]
            try:
                segment = tuple(float(value) for value in coords)
            except (TypeError, ValueError):
                continue
            if not all(pd.notna(value) for value in segment):
                continue
            key = (str(row.get("file_id") or ""), str(row.get("sheet_id") or ""))
            segments_by_sheet.setdefault(key, []).append(segment)

        texts_by_sheet: dict[tuple[str, str], list[tuple[str, tuple[float, float, float, float]]]] = {}
        for row in _frame_records(frames.get("texts", pd.DataFrame())):
            value = str(row.get("normalized_text") or row.get("text") or "").strip()
            bbox = [row.get(name) for name in ("bbox_min_x", "bbox_min_y", "bbox_max_x", "bbox_max_y")]
            try:
                box = tuple(float(item) for item in bbox)
            except (TypeError, ValueError):
                continue
            if not value or not all(pd.notna(item) for item in box):
                continue
            key = (str(row.get("file_id") or ""), str(row.get("sheet_id") or ""))
            texts_by_sheet.setdefault(key, []).append((value, box))

        def is_frame_caption(value: str, bbox: tuple[float, float, float, float], rect) -> bool:
            if not any(char.isalpha() or "\u4e00" <= char <= "\u9fff" for char in value):
                return False
            x0, _, x1, y1 = rect
            tx0, ty0, tx1, ty1 = bbox
            if tx1 < x0 - FRAME_LABEL_GAP or tx0 > x1 + FRAME_LABEL_GAP:
                return False
            top_band = max(FRAME_LABEL_GAP, min((rect[3] - rect[1]) * 0.25, 12.0))
            return ty1 >= y1 - top_band and ty0 <= y1 + FRAME_LABEL_GAP

        frame_boundaries = {}
        for key, segments in segments_by_sheet.items():
            unique_rectangles = sorted(set(rectangles(segments)))
            labelled = []
            for rect in unique_rectangles:
                captions = sorted({value for value, bbox in texts_by_sheet.get(key, [])
                                   if is_frame_caption(value, bbox, rect)})
                if captions:
                    labelled.append({"rect": rect, "label": " | ".join(captions), "captions": captions})
            frame_boundaries[key] = labelled

        frame_connect_dots = {}
        for row in _frame_records(frames.get("sw_connect_dots", pd.DataFrame())):
            try:
                point = (float(row["x"]), float(row["y"]))
            except (KeyError, TypeError, ValueError):
                continue
            if not all(pd.notna(value) for value in point):
                continue
            key = (str(row.get("file_id") or ""), str(row.get("sheet_id") or ""))
            frame_connect_dots.setdefault(key, []).append(point)

        frame_port_labels = {}
        for row in _frame_records(frames.get("sw_ports", pd.DataFrame())):
            port_id = str(row.get("record_id") or "")
            label = _json_dict(row.get("label"))
            value = str(label.get("normalized") or label.get("value") or "").strip()
            if not port_id or not value:
                continue
            key = (str(row.get("file_id") or ""), str(row.get("sheet_id") or ""))
            frame_port_labels.setdefault(key, {})[port_id] = value

    return GapFacts(internal_wires=internal_wires, continuity_ports=continuity_ports, line_geometry=line_geometry,
                    frame_boundaries=frame_boundaries, frame_connect_dots=frame_connect_dots,
                    frame_port_labels=frame_port_labels)


_GAP_DIAGNOSTIC_COLUMNS = (
    "record_id", "object_key", "file_id", "sheet_id", "line_group_id", "state", "suppressed_by",
    "reason_codes", "terminal_port_ids", "coords", "left_category", "right_category", "left_value", "right_value",
    "pair_id", "frame_rect", "frame_label", "frame_contact",
)


def _write_gap_diagnostics(audit_dir: Path, gap, diagnostic_issues: list) -> None:
    """Persist full non-user issue details and observations closed by the gate."""
    audit_dir.mkdir(parents=True, exist_ok=True)
    rows = [
        {name: (json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict, tuple)) else value)
         for name, value in row.items()}
        for row in gap.suppressed
    ]
    pd.DataFrame(rows, columns=list(_GAP_DIAGNOSTIC_COLUMNS)).to_parquet(
        audit_dir / "sw_recognition_diagnostics.parquet", index=False)
    by_step: dict[str, int] = {}
    for row in gap.suppressed:
        by_step[row["suppressed_by"]] = by_step.get(row["suppressed_by"], 0) + 1
    (audit_dir / "sw_recognition_gate.json").write_text(
        json.dumps({"suppressed_by": by_step, "stats": gap.stats}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    from collections import Counter, defaultdict

    issue_frame = _issue_frame(diagnostic_issues)
    (audit_dir / "recognition_gap_diagnostics.jsonl").write_text(
        issue_frame.to_json(orient="records", lines=True, force_ascii=False),
        encoding="utf-8",
    )
    by_rule = Counter()
    by_handling = Counter()
    by_presentation = Counter()
    by_reason = Counter()
    by_observation_reason = Counter()
    by_sheet = defaultdict(lambda: {"issue_count": 0, "unclosed_count": 0, "issue_ids": [], "sheet_id": None,
                                    "sheet_no": None, "filename": None})
    for issue in diagnostic_issues:
        evidence = issue.evidence or {}
        by_rule[issue.rule_id] += 1
        by_handling[str(evidence.get("handling_class") or "other")] += 1
        by_presentation[str(evidence.get("presentation") or "issue")] += 1
        resolution_reasons = evidence.get("resolution_reason_codes")
        if not resolution_reasons:
            resolution_reasons = [
                reason
                for observation in evidence.get("resolution_observations") or []
                for reason in (observation.get("reason_codes") or [])
            ]
        if not resolution_reasons:
            resolution_reasons = evidence.get("reason_codes") or ["unspecified"]
        for reason in resolution_reasons:
            by_reason[str(reason)] += 1
        for reason in evidence.get("reason_codes") or []:
            by_observation_reason[str(reason)] += 1
        sheet_key = str(issue.sheet_id or "project")
        sheet = by_sheet[sheet_key]
        sheet["sheet_id"] = issue.sheet_id
        sheet["sheet_no"] = issue.sheet_no
        sheet["filename"] = issue.filename
        sheet["issue_count"] += 1
        if issue.rule_id == "R-RECOGNITION-GAP":
            sheet["unclosed_count"] += 1
        sheet["issue_ids"].append(issue.issue_id)
    summary = {
        "schema_version": "recognition-diagnostics-v1",
        "diagnostic_count": len(diagnostic_issues),
        "unclosed_count": sum(1 for issue in diagnostic_issues if issue.rule_id == "R-RECOGNITION-GAP"),
        "by_rule": dict(sorted(by_rule.items())),
        "by_handling_class": dict(sorted(by_handling.items())),
        "by_presentation": dict(sorted(by_presentation.items())),
        "by_reason_code": dict(sorted(by_reason.items())),
        "by_observation_reason_code": dict(sorted(by_observation_reason.items())),
        "by_sheet": sorted(by_sheet.values(), key=lambda item: (str(item["sheet_no"] or ""), str(item["sheet_id"] or ""))),
        "suppressed_count": len(gap.suppressed),
        "suppressed_by": dict(sorted(by_step.items())),
        "gate_stats": gap.stats,
    }
    (audit_dir / "recognition_gap_diagnostic_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _coverage_ratio(project_dir: Path) -> float | None:
    findings_path = project_dir / "findings" / "findings.json"
    if not findings_path.is_file():
        return None
    try:
        findings = json.loads(findings_path.read_text(encoding="utf-8"))
        value = findings.get("entity_coverage_summary", {}).get("coverage_ratio")
        return float(value) if value is not None else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _sheet_record(row: pd.Series) -> SheetRecord:
    return SheetRecord(
        sheet_id=str(row["sheet_id"]),
        file_id=str(row["file_id"]),
        filename=str(row["filename"]),
        sheet_order=int(row["sheet_order"]),
        sheet_no=_nullable_str(row.get("sheet_no")),
        sheet_title=_nullable_str(row.get("sheet_title")) or "",
        sheet_category=_nullable_str(row.get("sheet_category")),
        audit_role=_nullable_str(row.get("audit_role")) or "secondary",
        page_no_source=_nullable_str(row.get("page_no_source")) or "unknown",
        is_primary_audit_candidate=bool(row.get("is_primary_audit_candidate", False)),
        source_refs=_json_list(row.get("source_refs")),
        warnings=_json_list(row.get("warnings")),
        layout_name=_nullable_str(row.get("layout_name")),
        drawing_units=_nullable_str(row.get("drawing_units")),
        extent_bbox=_json_bbox(row.get("extent_bbox")),
        frame_bbox=_json_bbox(row.get("frame_bbox")),
        title_block_bbox=_json_bbox(row.get("title_block_bbox")),
        audit_area_bbox=_json_bbox(row.get("audit_area_bbox")),
        page_type_confidence=_nullable_float(row.get("page_type_confidence")),
        route_target=_nullable_str(row.get("route_target")),
        audit_disposition=_nullable_str(row.get("audit_disposition")),
    )


def _line_group(row: pd.Series) -> LineGroup:
    return LineGroup(
        line_group_id=str(row["line_group_id"]),
        sheet_id=str(row["sheet_id"]),
        file_id=str(row["file_id"]),
        start_x=float(row["start_x"]),
        start_y=float(row["start_y"]),
        end_x=float(row["end_x"]),
        end_y=float(row["end_y"]),
        length=float(row["length"]),
        wire_candidate_score=float(row["wire_candidate_score"]),
        member_line_ids=_json_list(row.get("member_line_ids")),
        layer_hints=_json_list(row.get("layer_hints")),
        orientation=_nullable_str(row.get("orientation")) or "horizontal",
        row_band_id=_nullable_str(row.get("row_band_id")),
    )


def _pair(row: pd.Series) -> Pair:
    return Pair(
        pair_id=str(row["pair_id"]),
        line_group_id=_nullable_str(row.get("line_group_id")),
        sheet_id=_nullable_str(row.get("sheet_id")) or "",
        file_id=_nullable_str(row.get("file_id")) or "",
        selected_pair_candidate_id=_nullable_str(row.get("selected_pair_candidate_id")),
        left_value=_nullable_str(row.get("left_value")),
        right_value=_nullable_str(row.get("right_value")),
        confidence=float(row.get("confidence", 0.0)),
        status=_nullable_str(row.get("status")) or "review",
        rationale=_nullable_str(row.get("rationale")) or "",
        alternative_pair_candidate_ids=_json_list(row.get("alternative_pair_candidate_ids")),
        confidence_bucket=_nullable_str(row.get("confidence_bucket")),
        evidence=_json_dict(row.get("evidence")),
        left_candidate_id=_nullable_str(row.get("left_candidate_id")),
        right_candidate_id=_nullable_str(row.get("right_candidate_id")),
        left_text_id=_nullable_str(row.get("left_text_id")),
        right_text_id=_nullable_str(row.get("right_text_id")),
        left_coord_x=_nullable_float(row.get("left_coord_x")),
        left_coord_y=_nullable_float(row.get("left_coord_y")),
        right_coord_x=_nullable_float(row.get("right_coord_x")),
        right_coord_y=_nullable_float(row.get("right_coord_y")),
        pair_key=_nullable_str(row.get("pair_key")),
        left_score=_nullable_float(row.get("left_score")),
        right_score=_nullable_float(row.get("right_score")),
        wire_score=_nullable_float(row.get("wire_score")),
        ambiguity_gap=_nullable_float(row.get("ambiguity_gap")),
        pair_kind=_nullable_str(row.get("pair_kind")) or "ordinary_pair",
    )


def _terminal_candidate(row: pd.Series) -> TerminalCandidate:
    return TerminalCandidate(
        candidate_id=str(row["candidate_id"]),
        line_group_id=str(row["line_group_id"]),
        sheet_id=str(row["sheet_id"]),
        file_id=str(row["file_id"]),
        side=str(row["side"]),
        text_id=str(row["text_id"]),
        text=str(row["text"]),
        value=_nullable_str(row.get("value")),
        score=float(row.get("score", 0.0)),
        status=_nullable_str(row.get("status")) or "rejected",
        rejection_reason=_nullable_str(row.get("rejection_reason")),
        endpoint_x=float(row.get("endpoint_x", 0.0)),
        endpoint_y=float(row.get("endpoint_y", 0.0)),
        distance_x=float(row.get("distance_x", 0.0)),
        distance_y=float(row.get("distance_y", 0.0)),
        text_insert_x=_nullable_float(row.get("text_insert_x")),
        text_insert_y=_nullable_float(row.get("text_insert_y")),
        vertical_alignment_score=_nullable_float(row.get("vertical_alignment_score")),
        horizontal_side_score=_nullable_float(row.get("horizontal_side_score")),
        text_type_score=_nullable_float(row.get("text_type_score")),
        height_score=_nullable_float(row.get("height_score")),
        rank=_nullable_int(row.get("rank")),
        source_block_name=_nullable_str(row.get("source_block_name")),
        channel=_nullable_str(row.get("channel")) or "terminal_numeric_channel",
        channel_detail=_nullable_str(row.get("channel_detail")),
    )


def _nullable_str(value: object) -> str | None:
    if value is None or (pd.api.types.is_scalar(value) and pd.isna(value)):
        return None
    text = str(value)
    return None if text == "None" else text


def _nullable_float(value: object) -> float | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _nullable_int(value: object) -> int | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _json_list(value: object) -> list[Any]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _json_dict(value: object) -> dict[str, Any]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _json_bbox(value: object) -> tuple[float, float, float, float] | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return None
    else:
        decoded = value
    if not isinstance(decoded, (list, tuple)) or len(decoded) != 4:
        return None
    return tuple(float(item) for item in decoded)
