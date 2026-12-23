from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


_COVERAGE_COMMANDS = {"load-result-coverage", "load-coverage-detail",
                      "set-coverage-decision", "export-coverage-learning"}
_LIGHTWEIGHT_COMMANDS = {
    *_COVERAGE_COMMANDS,
    "cleanup-stale-workspaces",
    "cleanup-workspaces",
    "compact-session-workspace",
    "delete-project-records",
    "list-recent-projects",
    "load-result",
    "load-result-summary",
    "load-result-issues",
    "load-result-diagnostics",
    "load-result-issue-detail",
    "set-issue-status",
}

_ISSUE_STATUSES = {"open", "ignored", "resolved", "false_positive"}


def _configure_text_stream_utf8(stream) -> None:
    if stream is not None and hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="strict")


def _bounded_recent_limit(value: str) -> int:
    limit = int(value)
    if not 1 <= limit <= 200:
        raise argparse.ArgumentTypeError("limit must be between 1 and 200")
    return limit


def _bounded_page_size(value: str) -> int:
    """Limit the per-request issue page size so a malicious caller cannot force
    the sidecar to materialize the full table.
    """

    size = int(value)
    if not 1 <= size <= 5000:
        raise argparse.ArgumentTypeError("limit must be between 1 and 5000")
    return size


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("offset must not be negative")
    return parsed


def _non_negative_seconds(value: str) -> float:
    seconds = float(value)
    if seconds < 0:
        raise argparse.ArgumentTypeError("seconds must not be negative")
    return seconds


def _run_lightweight_command(argv: list[str]) -> bool:
    if not argv or argv[0] not in _LIGHTWEIGHT_COMMANDS:
        return False

    from dwg_audit.desktop.state_store import DesktopStateStore
    from dwg_audit.desktop.state_store import IssueQueryFilters
    from dwg_audit.desktop.state_store import default_state_db_path

    command = argv[0]
    parser = argparse.ArgumentParser(prog=f"dwg-audit-sidecar {command}")
    parser.add_argument("--state-db", type=Path)
    if command in _COVERAGE_COMMANDS:
        from dwg_audit.desktop.coverage_review import ACTIONS, CANDIDATE_FILTERS, CONTACTS
        from dwg_audit.desktop.machine_prelabels import FILTERS

        parser.add_argument("--machine-prelabels", type=Path)
        parser.add_argument("--project-id", required=True)
        parser.add_argument("--run-id", required=True)
        if command == "load-result-coverage":
            parser.add_argument("--kind", choices=("port", "wire", "all"))
            parser.add_argument("--sheet-id")
            parser.add_argument("--status-filter")
            parser.add_argument("--decision-filter", choices=(
                "pending", "reviewed", "all", "contact_role", "ranker_difference", "ranker_multi_lead",
                "ranker_no_reference", "ranker_tied",
                "ranker_local_pin", "ranker_symbol_display", "ranker_view_changed",
                *CANDIDATE_FILTERS, *ACTIONS, *FILTERS))
            parser.add_argument("--search")
            parser.add_argument("--limit", type=_bounded_page_size, default=100)
            parser.add_argument("--offset", type=_non_negative_int, default=0)
        elif command == "load-coverage-detail":
            parser.add_argument("--item-id", required=True)
            parser.add_argument("--alternative-search")
        elif command == "set-coverage-decision":
            parser.add_argument("--item-id", required=True)
            parser.add_argument("--action", choices=(*ACTIONS, "undo"), required=True)
            parser.add_argument("--contact", choices=CONTACTS)
            parser.add_argument("--alternative-id")
            parser.add_argument("--note")
    elif command == "list-recent-projects":
        parser.add_argument("--limit", type=_bounded_recent_limit, default=20)
        parser.add_argument("--workspace-root", type=Path)
        parser.add_argument("--older-than-seconds", type=_non_negative_seconds, default=3600.0)
    elif command == "load-result":
        parser.add_argument("--project-id", required=True)
        parser.add_argument("--run-id")
    elif command == "load-result-summary":
        parser.add_argument("--project-id", required=True)
        parser.add_argument("--run-id")
    elif command == "load-result-issues":
        parser.add_argument("--project-id", required=True)
        parser.add_argument("--run-id")
        parser.add_argument("--limit", type=_bounded_page_size, default=200)
        parser.add_argument("--offset", type=_non_negative_int, default=0)
        parser.add_argument("--search")
        parser.add_argument("--severity")
        parser.add_argument("--rule-id")
        parser.add_argument("--status-filter")
        parser.add_argument("--triage")
        parser.add_argument("--handling")
    elif command == "load-result-diagnostics":
        parser.add_argument("--project-id", required=True)
        parser.add_argument("--run-id")
        parser.add_argument("--limit", type=_bounded_page_size, default=100)
        parser.add_argument("--offset", type=_non_negative_int, default=0)
    elif command == "load-result-issue-detail":
        parser.add_argument("--project-id", required=True)
        parser.add_argument("--issue-id", required=True)
        parser.add_argument("--run-id")
    elif command == "delete-project-records":
        parser.add_argument("--project-id", action="append", required=True)
        parser.add_argument("--workspace-root", type=Path)
    elif command == "set-issue-status":
        parser.add_argument("--project-id", required=True)
        parser.add_argument("--issue-id", required=True)
        parser.add_argument("--status", choices=sorted(_ISSUE_STATUSES), required=True)
        parser.add_argument("--run-id")
    else:
        parser.add_argument(
            "--workspace-root",
            type=Path,
            required=command == "compact-session-workspace",
        )
        parser.add_argument("--preview-cache-root", type=Path)
        if command == "compact-session-workspace":
            parser.add_argument("--session-id", required=True)
        elif command == "cleanup-stale-workspaces":
            parser.add_argument("--older-than-seconds", type=_non_negative_seconds, default=3600.0)
    options = parser.parse_args(argv[1:])

    db_path = (options.state_db or default_state_db_path()).expanduser().resolve()
    store = DesktopStateStore(db_path)
    if command in _COVERAGE_COMMANDS:
        arguments = vars(options).copy()
        arguments.pop("state_db")
        try:
            payload = store.coverage_request(command=command, **arguments)
        except ValueError as exc:
            parser.exit(1, f"{exc}\n")
    elif command == "list-recent-projects":
        if options.workspace_root is not None:
            from dwg_audit.desktop.lifecycle import cleanup_stale_workspaces

            cleanup_stale_workspaces(
                workspace_root=options.workspace_root,
                state_db_path=db_path,
                older_than_seconds=options.older_than_seconds,
            )
        payload = {"projects": store.list_recent_projects(limit=options.limit)}
    elif command == "load-result":
        payload = store.load_latest_project_result(options.project_id, run_id=options.run_id)
        if payload is None:
            parser.error(f"No stored result found for project_id={options.project_id}")
    elif command == "load-result-summary":
        payload = store.load_project_summary(options.project_id, run_id=options.run_id)
        if payload is None:
            parser.error(f"No stored result found for project_id={options.project_id}")
    elif command == "load-result-issues":
        payload = store.load_project_issues_page(
            options.project_id,
            run_id=options.run_id,
            limit=options.limit,
            offset=options.offset,
            filters=IssueQueryFilters(
                search=options.search,
                severity=options.severity,
                rule_id=options.rule_id,
                status=options.status_filter,
                triage=options.triage,
                handling=options.handling,
            ),
        )
        if payload is None:
            parser.error(f"No stored result found for project_id={options.project_id}")
    elif command == "load-result-diagnostics":
        from dwg_audit.desktop.sidecar import load_project_diagnostics

        payload = load_project_diagnostics(
            project_id=options.project_id,
            run_id=options.run_id,
            limit=options.limit,
            offset=options.offset,
            state_db_path=db_path,
        )
        if payload is None:
            parser.error(f"No stored result found for project_id={options.project_id}")
    elif command == "load-result-issue-detail":
        run = store.load_run_for_project(options.project_id, run_id=options.run_id)
        if run is None:
            parser.error(f"No stored result found for project_id={options.project_id}")
        payload = store.load_project_issue_detail(
            options.project_id,
            run_id=str(run["run_id"]),
            issue_id=options.issue_id,
        )
    elif command == "set-issue-status":
        if hasattr(store, "load_run_for_project"):
            latest_run = store.load_run_for_project(options.project_id, run_id=options.run_id)
        else:
            runs = store.list_runs_for_project(options.project_id)
            latest_run = next(
                (
                    run
                    for run in runs
                    if options.run_id is None or str(run.get("run_id")) == options.run_id
                ),
                None,
            )
        if latest_run is None:
            parser.error(f"No stored result found for project_id={options.project_id}")
        # Legacy un-compacted runs still mirror status into parquet/JSON, so
        # preserve their full CLI path. Compact desktop runs are SQLite-only.
        if str(latest_run.get("artifact_dir") or "").strip():
            return False
        issue = store.update_issue_status(
            run_id=str(latest_run["run_id"]),
            issue_id=options.issue_id,
            status=options.status,
        )
        if issue is None:
            parser.error(f"No stored issue found for issue_id={options.issue_id}")
        payload = {
            "project_id": options.project_id,
            "run_id": latest_run["run_id"],
            "issue_id": options.issue_id,
            "status": options.status,
            "issue": issue,
        }
    elif command == "delete-project-records":
        from dwg_audit.desktop.sidecar import DELETE_BUSY_MESSAGE
        from dwg_audit.desktop.sidecar import delete_project_records

        try:
            payload = delete_project_records(
                project_ids=list(options.project_id),
                workspace_root=options.workspace_root,
                state_db_path=db_path,
            )
        except BlockingIOError:
            parser.exit(1, DELETE_BUSY_MESSAGE + "\n")
    else:
        from dwg_audit.desktop.lifecycle import cleanup_stale_workspaces
        from dwg_audit.desktop.lifecycle import cleanup_transient_workspaces
        from dwg_audit.desktop.lifecycle import compact_session_workspace

        if command == "compact-session-workspace":
            payload = compact_session_workspace(
                session_id=options.session_id,
                workspace_root=options.workspace_root,
                state_db_path=db_path,
            )
        elif command == "cleanup-stale-workspaces":
            payload = cleanup_stale_workspaces(
                workspace_root=options.workspace_root,
                state_db_path=db_path,
                preview_cache_root=options.preview_cache_root,
                older_than_seconds=options.older_than_seconds,
            )
        else:
            payload = cleanup_transient_workspaces(
                workspace_root=options.workspace_root,
                state_db_path=db_path,
                preview_cache_root=options.preview_cache_root,
            )

    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    sys.stdout.flush()
    return True


def _run_oda_worker_command(argv: list[str]) -> int | None:
    """Dispatch the frozen one-shot ODA worker before importing the full CLI."""

    if not argv or argv[0] != "oda-worker":
        return None
    from dwg_audit.readers.oda_worker import main as run_oda_worker

    return int(run_oda_worker(argv[1:]))


def _terminal_model_info() -> dict:
    """Load the embedded networks and exercise their production inference."""
    import numpy as np

    from dwg_audit import _lead_weights, _port_reader_weights, _terminal_weights, terminal_lead_ranker
    from dwg_audit.audit.port_features import NEIGHBOUR_FEATURES, PORT_FEATURES, TEXT_FEATURES, padded_inputs
    from dwg_audit.audit.port_reader import bundled_network
    from dwg_audit.terminal_label_ranker import bundled_model, score

    def probe(model, checksum):
        return dict(version=model["version"], sha256=checksum,
                    probe=score(model, [0.5] * len(model["features"])))

    network = bundled_network()
    names = network.read(padded_inputs([np.full((1, TEXT_FEATURES), .5)], [np.full(PORT_FEATURES, .5)],
                                       [np.full((1, NEIGHBOUR_FEATURES), .5)]))[0]
    return dict(**probe(bundled_model(), _terminal_weights.SHA256),
                lead=probe(terminal_lead_ranker.bundled_model(), _lead_weights.SHA256),
                port_reader=dict(version=network.version, sha256=_port_reader_weights.SHA256,
                                 probe=float(names[0, 0])))


def main() -> None:
    # Rust expects JSON bytes to be UTF-8 regardless of the Windows code page.
    _configure_text_stream_utf8(sys.stdout)
    _configure_text_stream_utf8(sys.stderr)
    if sys.argv[1:] == ["terminal-model-info"]:
        print(json.dumps(_terminal_model_info(), allow_nan=False))
        return
    worker_exit = _run_oda_worker_command(sys.argv[1:])
    if worker_exit is not None:
        raise SystemExit(worker_exit)
    if _run_lightweight_command(sys.argv[1:]):
        return

    from dwg_audit.cli import run

    run()


if __name__ == "__main__":
    main()
