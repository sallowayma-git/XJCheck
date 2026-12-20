from __future__ import annotations

import json
import sqlite3
import zlib
import shutil
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

from dwg_audit.desktop import coverage_review
from dwg_audit.domain.issue_locations import derive_locations_from_refs
from dwg_audit.domain.issue_layers import USER_VISIBLE_RULE_IDS
from dwg_audit.domain.superworks_conflict_wording import terminal_block_overlap_wording


_PREVIEW_GEOMETRY_SCHEMA_VERSION = 2
_USER_VISIBLE_RULE_IDS = tuple(sorted(USER_VISIBLE_RULE_IDS))
_USER_VISIBLE_RULES_SQL = ",".join("?" for _ in _USER_VISIBLE_RULE_IDS)


def default_state_db_path() -> Path:
    local_app_data = Path.home() / "AppData" / "Local"
    return local_app_data / "dwg-audit" / "desktop_state.db"


@dataclass(slots=True)
class StoredRun:
    run_id: str
    session_id: str
    project_id: str
    project_name: str
    input_root: str
    artifact_dir: str
    created_at: str
    updated_at: str
    status: str
    sheet_count: int
    pair_count: int
    issue_count: int
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class IssueQueryFilters:
    search: str | None = None
    severity: str | None = None
    rule_id: str | None = None
    status: str | None = None
    triage: str | None = None
    handling: str | None = None


class DesktopStateStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def record_run(
        self,
        *,
        run_id: str,
        session_id: str,
        project_id: str,
        project_name: str,
        input_root: str,
        artifact_dir: str,
        status: str,
        sheet_count: int,
        pair_count: int,
        issue_count: int,
        metadata: dict[str, Any] | None = None,
        series_chains: dict[str, Any] | None = None,
        _connection: sqlite3.Connection | None = None,
    ) -> None:
        now = _now_iso()
        payload = json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True)
        series_chains_payload = (
            json.dumps(series_chains, ensure_ascii=False, sort_keys=True)
            if series_chains is not None
            else None
        )
        with (nullcontext(_connection) if _connection is not None else self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id,
                    session_id,
                    project_id,
                    project_name,
                    input_root,
                    artifact_dir,
                    created_at,
                    updated_at,
                    status,
                    sheet_count,
                    pair_count,
                    issue_count,
                    metadata_json,
                    series_chains_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    project_id=excluded.project_id,
                    project_name=excluded.project_name,
                    input_root=excluded.input_root,
                    artifact_dir=excluded.artifact_dir,
                    updated_at=excluded.updated_at,
                    status=excluded.status,
                    sheet_count=excluded.sheet_count,
                    pair_count=excluded.pair_count,
                    issue_count=excluded.issue_count,
                    metadata_json=excluded.metadata_json,
                    series_chains_json=excluded.series_chains_json
                """,
                (
                    run_id,
                    session_id,
                    project_id,
                    project_name,
                    input_root,
                    artifact_dir,
                    now,
                    now,
                    status,
                    sheet_count,
                    pair_count,
                    issue_count,
                    payload,
                    series_chains_payload,
                ),
            )

            self._remember_recent(conn, dict(run_id=run_id, session_id=session_id, project_id=project_id,
                project_name=project_name, input_root=input_root, artifact_dir=artifact_dir, updated_at=now,
                status=status, sheet_count=sheet_count, pair_count=pair_count, issue_count=issue_count,
                coverage_project_key=(metadata or {}).get("coverage_project_key")))

    def replace_issue_summaries(self, run_id: str, issues: list[dict[str, Any]], *, _connection: sqlite3.Connection | None = None) -> None:
        issues = [
            issue for issue in issues
            if str(issue.get("rule_id") or "") in USER_VISIBLE_RULE_IDS
        ]
        with (nullcontext(_connection) if _connection is not None else self._connect()) as conn:
            conn.execute("DELETE FROM issue_summaries WHERE run_id = ?", (run_id,))
            conn.executemany(
                """
                INSERT INTO issue_summaries (
                    run_id,
                    issue_id,
                    rule_id,
                    issue_type,
                    title,
                    summary,
                    explanation,
                    recommended_action,
                    severity,
                    status,
                    confidence,
                    sheet_id,
                    file_id,
                    filename,
                    sheet_no,
                    line_group_id,
                    left_value,
                    right_value,
                    primary_pair_id,
                    one_to_many_classification,
                    handling_class,
                    evidence_json,
                    evidence_refs_json,
                    related_pair_ids_json,
                    sheet_ids_json,
                    values_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        str(issue.get("issue_id") or ""),
                        str(issue.get("rule_id") or ""),
                        str(issue.get("issue_type") or issue.get("rule_id") or ""),
                        str(issue.get("title") or issue.get("message") or ""),
                        str(issue.get("summary") or issue.get("title") or issue.get("message") or ""),
                        str(issue.get("explanation") or ""),
                        str(issue.get("recommended_action") or ""),
                        str(issue.get("severity") or ""),
                        str(issue.get("status") or ""),
                        float(issue.get("confidence") or 0.0),
                        str(issue.get("sheet_id") or ""),
                        str(issue.get("file_id") or ""),
                        str(issue.get("filename") or ""),
                        str(issue.get("sheet_no") or ""),
                        str(issue.get("line_group_id") or ""),
                        str(issue.get("left_value") or ""),
                        str(issue.get("right_value") or ""),
                        str(issue.get("primary_pair_id") or ""),
                        str(issue.get("one_to_many_classification") or ""),
                        _derive_issue_handling_class(
                            rule_id=str(issue.get("rule_id") or ""),
                            severity=str(issue.get("severity") or ""),
                            confidence=float(issue.get("confidence") or 0.0),
                            evidence=issue.get("evidence") if isinstance(issue.get("evidence"), dict) else {},
                            triage=str(issue.get("one_to_many_classification") or ""),
                            explicit=str(issue.get("handling_class") or ""),
                        ),
                        json.dumps(issue.get("evidence") or {}, ensure_ascii=False, sort_keys=True),
                        json.dumps(issue.get("evidence_refs") or [], ensure_ascii=False, sort_keys=True),
                        json.dumps(issue.get("related_pair_ids") or [], ensure_ascii=False, sort_keys=True),
                        json.dumps(issue.get("sheet_ids") or [], ensure_ascii=False, sort_keys=True),
                        json.dumps(issue.get("values") or [], ensure_ascii=False, sort_keys=True),
                    )
                    for issue in issues
                ],
            )

    def replace_diagnostic_summaries(
        self,
        run_id: str,
        diagnostics: list[dict[str, Any]],
        *,
        _connection: sqlite3.Connection | None = None,
    ) -> None:
        rows = [
            (
                run_id,
                str(item.get("issue_id") or ""),
                str(item.get("rule_id") or ""),
                json.dumps(item, ensure_ascii=False, sort_keys=True),
            )
            for item in diagnostics
        ]
        with (nullcontext(_connection) if _connection is not None else self._connect()) as conn:
            conn.execute("DELETE FROM diagnostic_summaries WHERE run_id = ?", (run_id,))
            conn.executemany(
                "INSERT INTO diagnostic_summaries (run_id, diagnostic_id, rule_id, payload_json) VALUES (?, ?, ?, ?)",
                rows,
            )

    def replace_page_findings(self, run_id: str, page_findings: list[dict[str, Any]], *, _connection: sqlite3.Connection | None = None) -> None:
        with (nullcontext(_connection) if _connection is not None else self._connect()) as conn:
            conn.execute("DELETE FROM page_findings WHERE run_id = ?", (run_id,))
            conn.executemany(
                """
                INSERT INTO page_findings (
                    run_id,
                    sheet_id,
                    file_id,
                    filename,
                    sheet_no,
                    sheet_order,
                    sheet_title,
                    page_type,
                    page_type_confidence,
                    audit_role,
                    route_target,
                    layout_summary_json,
                    structure_summary_json,
                    recognition_strategy,
                    number_matching_strategy,
                    high_confidence_signals_json,
                    open_questions_json,
                    warnings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        run_id,
                        str(item.get("sheet_id") or ""),
                        str(item.get("file_id") or ""),
                        str(item.get("filename") or ""),
                        str(item.get("sheet_no") or ""),
                        int(item.get("sheet_order") or 0),
                        str(item.get("sheet_title") or ""),
                        str(item.get("page_type") or ""),
                        float(item.get("page_type_confidence") or 0.0),
                        str(item.get("audit_role") or ""),
                        str(item.get("route_target") or ""),
                        json.dumps(item.get("layout_summary") or {}, ensure_ascii=False, sort_keys=True),
                        json.dumps(item.get("structure_summary") or {}, ensure_ascii=False, sort_keys=True),
                        str(item.get("recognition_strategy") or ""),
                        str(item.get("number_matching_strategy") or ""),
                        json.dumps(item.get("high_confidence_signals") or [], ensure_ascii=False, sort_keys=True),
                        json.dumps(item.get("open_questions") or [], ensure_ascii=False, sort_keys=True),
                        json.dumps(item.get("warnings") or [], ensure_ascii=False, sort_keys=True),
                    )
                    for item in page_findings
                ],
            )

    def list_recent_projects(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(f"""SELECT r.payload_json, u.run_id AS stored_run_id, u.artifact_dir,
                    (SELECT COUNT(*) FROM issue_summaries i
                     WHERE i.run_id = u.run_id AND i.rule_id IN ({_USER_VISIBLE_RULES_SQL})) AS visible_issue_count
                FROM recent_projects r LEFT JOIN runs u ON u.run_id = json_extract(r.payload_json, '$.run_id')
                ORDER BY r.updated_at DESC, r.rowid DESC LIMIT ?""",
                (*_USER_VISIBLE_RULE_IDS, min(20, max(0, limit))),
            ).fetchall()
        result = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            payload["snapshot_available"] = row["stored_run_id"] is not None
            payload["artifact_dir"] = row["artifact_dir"] or ""
            if row["stored_run_id"] is not None:
                payload["issue_count"] = int(row["visible_issue_count"] or 0)
            result.append(payload)
        return result

    @staticmethod
    def _remember_recent(conn, payload):
        conn.execute("""INSERT INTO recent_projects(project_id, updated_at, payload_json) VALUES (?, ?, ?)
            ON CONFLICT(project_id) DO UPDATE SET updated_at=excluded.updated_at, payload_json=excluded.payload_json""",
            (payload["project_id"], payload["updated_at"], json.dumps(payload, ensure_ascii=False)))
        conn.execute("""DELETE FROM recent_projects WHERE project_id NOT IN
            (SELECT project_id FROM recent_projects ORDER BY updated_at DESC, rowid DESC LIMIT 20)""")

    @staticmethod
    def _retain_session(conn, session_id):
        for table in ("preview_geometries", "page_findings", "issue_summaries", "diagnostic_summaries",
                      "page_facts", "coverage_items"):
            conn.execute(f"DELETE FROM {table} WHERE run_id IN (SELECT run_id FROM runs WHERE ? IS NULL OR session_id != ?)", (session_id, session_id))
        conn.execute("DELETE FROM runs WHERE ? IS NULL OR session_id != ?", (session_id, session_id))

    def commit_session_snapshot(self, session_id: str, projects: list[dict[str, Any]]) -> None:
        """Replace the whole successful batch atomically; failures retain the previous snapshot."""
        if not session_id or not projects:
            raise ValueError("A snapshot requires a nonempty session and at least one project")
        run_ids = [p["run"]["run_id"] for p in projects]
        if len(set(run_ids)) != len(run_ids) or any(p["run"]["session_id"] != session_id for p in projects):
            raise ValueError("Snapshot projects must have unique run ids and the same session")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for project in projects:
                run = project["run"]
                if run["status"] != "completed":
                    raise ValueError("An incomplete batch cannot replace the successful snapshot")
                if run["sheet_count"] <= 0:
                    raise ValueError("A project without drawing pages cannot replace the successful snapshot")
                # Even a legacy re-import without inventory must retain the scoped
                # key so explicit project deletion can clear its review history.
                run = {**run, "metadata": {**(run.get("metadata") or {}),
                        "coverage_project_key": coverage_review.project_key(project),
                        "coverage_available": "coverage" in project}}
                self.record_run(**run, _connection=conn)
                coverage_review.replace_inventory(conn, project)
                self.replace_issue_summaries(run["run_id"], project["issues"], _connection=conn)
                self.replace_diagnostic_summaries(
                    run["run_id"], project.get("diagnostics", []), _connection=conn
                )
                self.replace_page_findings(run["run_id"], project["pages"], _connection=conn)
                self.replace_preview_geometries(run["run_id"], project["geometries"], _connection=conn)
                conn.execute("DELETE FROM page_facts WHERE run_id = ?", (run["run_id"],))
                if project.get("page_facts"):
                    conn.execute("INSERT INTO page_facts VALUES (?, ?, ?)", (run["run_id"], project["project_root"],
                        sqlite3.Binary(zlib.compress(json.dumps(project["page_facts"], ensure_ascii=False, separators=(",", ":")).encode(), 6))))
            self._retain_session(conn, session_id)

    def coverage_request(self, project_id: str, run_id: str, command: str, **options) -> dict:
        from dwg_audit.desktop.machine_prelabels import locate

        labels = locate(self.db_path, options.pop("machine_prelabels", None))
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE" if command == "set-coverage-decision" else "BEGIN")
            review = coverage_review.CoverageReview(conn, project_id, run_id, labels)
            handler = {"load-result-coverage": review.page, "load-coverage-detail": review.detail,
                       "coverage-preview": review.preview,
                       "set-coverage-decision": review.decide, "export-coverage-learning": review.export}
            return handler[command](**options)

    def load_current_page_facts(self) -> dict:
        with self._connect() as conn:
            rows = conn.execute("SELECT project_root, facts_blob FROM page_facts f JOIN runs r ON f.run_id=r.run_id WHERE r.status='completed'").fetchall()
        return {r["project_root"]: json.loads(zlib.decompress(r["facts_blob"])) for r in rows}

    def compact_database_if_needed(self) -> dict[str, Any]:
        """Reclaim a large obsolete snapshot only during idle workspace cleanup."""
        conn = self._connect()
        try:
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            free = conn.execute("PRAGMA freelist_count").fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            needed = free * page_size > 32 * 1024 * 1024 and free > pages * 0.25
            enough_space = shutil.disk_usage(self.db_path.parent).free > 2 * pages * page_size
            if needed and enough_space:
                conn.execute("VACUUM")
            return {"vacuumed": bool(needed and enough_space), "free_bytes": free * page_size}
        finally:
            conn.close()


    def load_latest_project_result(
        self,
        project_id: str,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            conn.execute("BEGIN")
            run_row = self._select_run_row(conn, project_id=project_id, run_id=run_id)
            if run_row is None:
                return None
            issue_rows = conn.execute(
                f"""
                SELECT *
                FROM issue_summaries
                WHERE run_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})
                ORDER BY
                    CASE severity
                        WHEN 'critical' THEN 0
                        WHEN 'major' THEN 1
                        WHEN 'minor' THEN 2
                        WHEN 'review' THEN 3
                        ELSE 9
                    END,
                    confidence DESC,
                    issue_id ASC
                """,
                (run_row["run_id"], *_USER_VISIBLE_RULE_IDS),
            ).fetchall()
            page_rows = conn.execute(
                """
                SELECT *
                FROM page_findings
                WHERE run_id = ?
                ORDER BY sheet_order ASC, sheet_id ASC
                """,
                (run_row["run_id"],),
            ).fetchall()
        return {
            "run": {**_row_to_run(run_row), "issue_count": len(issue_rows)},
            "issues": [_issue_row_to_summary(row) for row in issue_rows],
            "series_chains": (
                json.loads(run_row["series_chains_json"])
                if run_row["series_chains_json"]
                else None
            ),
            "page_findings": [
                {
                    "sheet_id": row["sheet_id"],
                    "file_id": row["file_id"] or None,
                    "filename": row["filename"],
                    "sheet_no": row["sheet_no"] or None,
                    "sheet_order": int(row["sheet_order"]),
                    "sheet_title": row["sheet_title"],
                    "page_type": row["page_type"],
                    "page_type_confidence": float(row["page_type_confidence"]),
                    "audit_role": row["audit_role"],
                    "route_target": row["route_target"],
                    "layout_summary": json.loads(row["layout_summary_json"] or "{}"),
                    "structure_summary": json.loads(row["structure_summary_json"] or "{}"),
                    "recognition_strategy": row["recognition_strategy"],
                    "number_matching_strategy": row["number_matching_strategy"],
                    "high_confidence_signals": json.loads(row["high_confidence_signals_json"] or "[]"),
                    "open_questions": json.loads(row["open_questions_json"] or "[]"),
                    "warnings": json.loads(row["warnings_json"] or "[]"),
                }
                for row in page_rows
            ],
        }

    def load_run_for_project(
        self,
        project_id: str,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a run without allowing a pinned id to fall back to latest."""

        with self._connect() as conn:
            row = self._select_run_row(conn, project_id=project_id, run_id=run_id)
        return _row_to_run(row) if row is not None else None

    def latest_run_for_project(self, project_id: str) -> dict[str, Any] | None:
        """Resolve the most recent run dict for ``project_id`` without loading issues."

        Used by sidecar helpers that previously piggy-backed on
        ``load_latest_project_result`` just to read the run id, which forced a
        full issues/page_findings scan on every status/problem mutation.
        """

        return self.load_run_for_project(project_id)

    def load_project_summary(
        self,
        project_id: str,
        run_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Read run identity and both counts from one SQLite snapshot."""

        with self._connect() as conn:
            conn.execute("BEGIN")
            row = self._select_run_row(conn, project_id=project_id, run_id=run_id)
            if row is None:
                return None
            page_count = conn.execute(
                "SELECT COUNT(*) FROM page_findings WHERE run_id = ?",
                (row["run_id"],),
            ).fetchone()
            issue_metadata = self._load_issue_metadata_conn(conn, run_id=row["run_id"])
            if json.loads(row["metadata_json"] or "{}").get("coverage_available"):
                review = coverage_review.CoverageReview(conn, project_id, row["run_id"])
                issue_metadata["candidate_summary"] = review.candidate_summary()
        run = _row_to_run(row)
        run["issue_count"] = int(issue_metadata["issue_stats"]["total"])
        return {
            "run": run,
            "issue_count": int(issue_metadata["issue_stats"]["total"]),
            "page_finding_count": int(page_count[0]) if page_count is not None else 0,
            **issue_metadata,
        }

    def count_issues(self, run_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM issue_summaries WHERE run_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})",
                (run_id, *_USER_VISIBLE_RULE_IDS),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def count_page_findings(self, run_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM page_findings WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def list_issue_summaries_page(
        self,
        run_id: str,
        *,
        limit: int,
        offset: int = 0,
        filters: IssueQueryFilters | None = None,
    ) -> dict[str, Any]:
        """Return one page of issue summaries with the same ordering as
        ``load_latest_project_result``.

        The ``total`` field is computed by a separate ``COUNT(*)`` so callers can
        render pager metadata without re-querying; ``limit`` and ``offset`` are
        echoed back so the caller can correlate the page with its request.
        """

        safe_limit = max(0, min(int(limit), 5000))
        safe_offset = max(0, int(offset))
        with self._connect() as conn:
            conn.execute("BEGIN")
            total, rows = self._list_issue_summaries_page_conn(
                conn,
                run_id=run_id,
                limit=safe_limit,
                offset=safe_offset,
                filters=filters,
            )

        return {
            "items": [_issue_row_to_summary(row) for row in rows],
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def replace_preview_geometries(self, run_id: str, geometries: list[dict[str, Any]], *, _connection: sqlite3.Connection | None = None) -> None:
        now = _now_iso()
        rows: list[tuple[str, str, int, sqlite3.Binary, str]] = []
        for geometry in geometries:
            sheet_id = str(geometry.get("sheet_id") or "").strip()
            if not sheet_id:
                continue
            schema_version = int(
                geometry.get("schema_version") or _PREVIEW_GEOMETRY_SCHEMA_VERSION
            )
            if schema_version not in {1, _PREVIEW_GEOMETRY_SCHEMA_VERSION}:
                raise ValueError(
                    f"unsupported preview geometry schema version: {schema_version}"
                )
            serialized = json.dumps(
                geometry,
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            rows.append(
                (
                    run_id,
                    sheet_id,
                    schema_version,
                    sqlite3.Binary(zlib.compress(serialized, level=6)),
                    now,
                )
            )

        with (nullcontext(_connection) if _connection is not None else self._connect()) as conn:
            conn.execute("DELETE FROM preview_geometries WHERE run_id = ?", (run_id,))
            conn.executemany(
                """
                INSERT INTO preview_geometries (
                    run_id,
                    sheet_id,
                    schema_version,
                    geometry_blob,
                    updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                rows,
            )

    def load_preview_geometry(self, run_id: str, sheet_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT schema_version, geometry_blob
                FROM preview_geometries
                WHERE run_id = ? AND sheet_id = ?
                LIMIT 1
                """,
                (run_id, sheet_id),
            ).fetchone()
        if row is None:
            return None
        try:
            schema_version = int(row["schema_version"])
        except (TypeError, ValueError):
            return None
        if schema_version not in {1, _PREVIEW_GEOMETRY_SCHEMA_VERSION}:
            return None
        try:
            payload = json.loads(zlib.decompress(bytes(row["geometry_blob"])).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        try:
            payload_schema_version = int(payload.get("schema_version") or schema_version)
        except (TypeError, ValueError):
            return None
        if payload_schema_version != schema_version:
            return None
        payload["run_id"] = str(run_id)
        payload["schema_version"] = schema_version
        payload["sheet_id"] = sheet_id
        return payload

    def load_project_issues_page(
        self,
        project_id: str,
        *,
        run_id: str | None,
        limit: int,
        offset: int = 0,
        filters: IssueQueryFilters | None = None,
    ) -> dict[str, Any] | None:
        """Resolve a pinned run and read its count/page in one snapshot."""

        safe_limit = max(0, min(int(limit), 5000))
        safe_offset = max(0, int(offset))
        with self._connect() as conn:
            conn.execute("BEGIN")
            row = self._select_run_row(conn, project_id=project_id, run_id=run_id)
            if row is None:
                return None
            visible_issue_count = conn.execute(
                f"SELECT COUNT(*) FROM issue_summaries WHERE run_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})",
                (row["run_id"], *_USER_VISIBLE_RULE_IDS),
            ).fetchone()
            total, rows = self._list_issue_summaries_page_conn(
                conn,
                run_id=row["run_id"],
                limit=safe_limit,
                offset=safe_offset,
                filters=filters,
            )
        return {
            "run": {**_row_to_run(row), "issue_count": int(visible_issue_count[0]) if visible_issue_count else 0},
            "items": [_issue_row_to_summary(item) for item in rows],
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def load_project_diagnostics_page(
        self,
        project_id: str,
        *,
        run_id: str | None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any] | None:
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        with self._connect() as conn:
            conn.execute("BEGIN")
            run_row = self._select_run_row(conn, project_id=project_id, run_id=run_id)
            if run_row is None:
                return None
            stored_count = conn.execute(
                "SELECT COUNT(*) FROM diagnostic_summaries WHERE run_id = ?",
                (run_row["run_id"],),
            ).fetchone()
            total = int(stored_count[0]) if stored_count is not None else 0
            if total:
                rows = conn.execute(
                    """
                    SELECT payload_json FROM diagnostic_summaries
                    WHERE run_id = ? ORDER BY diagnostic_id ASC LIMIT ? OFFSET ?
                    """,
                    (run_row["run_id"], safe_limit, safe_offset),
                ).fetchall()
                items = [json.loads(row["payload_json"]) for row in rows]
            else:
                total_row = conn.execute(
                    f"SELECT COUNT(*) FROM issue_summaries WHERE run_id = ? AND rule_id NOT IN ({_USER_VISIBLE_RULES_SQL})",
                    (run_row["run_id"], *_USER_VISIBLE_RULE_IDS),
                ).fetchone()
                total = int(total_row[0]) if total_row is not None else 0
                rows = conn.execute(
                    f"""
                    SELECT * FROM issue_summaries
                    WHERE run_id = ? AND rule_id NOT IN ({_USER_VISIBLE_RULES_SQL})
                    ORDER BY issue_id ASC LIMIT ? OFFSET ?
                    """,
                    (run_row["run_id"], *_USER_VISIBLE_RULE_IDS, safe_limit, safe_offset),
                ).fetchall()
                items = [_issue_row_to_summary(row) for row in rows]
        return {
            "run": {**_row_to_run(run_row), "issue_count": self.count_issues(str(run_row["run_id"]))},
            "items": items,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
        }

    def load_issue_summary(self, run_id: str, issue_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT *
                FROM issue_summaries
                WHERE run_id = ? AND issue_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})
                """,
                (run_id, issue_id, *_USER_VISIBLE_RULE_IDS),
            ).fetchone()
        return _issue_row_to_summary(row) if row is not None else None

    def load_project_issue_detail(
        self,
        project_id: str,
        *,
        run_id: str | None,
        issue_id: str,
    ) -> dict[str, Any] | None:
        """Resolve a run and issue together; missing issues return ``None``."""

        with self._connect() as conn:
            conn.execute("BEGIN")
            run_row = self._select_run_row(conn, project_id=project_id, run_id=run_id)
            if run_row is None:
                return None
            issue_row = conn.execute(
                f"""
                SELECT *
                FROM issue_summaries
                WHERE run_id = ? AND issue_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})
                """,
                (run_row["run_id"], issue_id, *_USER_VISIBLE_RULE_IDS),
            ).fetchone()
        if issue_row is None:
            return None
        return {
            "run": {**_row_to_run(run_row), "issue_count": self.count_issues(str(run_row["run_id"]))},
            "issue": _issue_row_to_summary(issue_row),
        }

    def load_page_findings(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM page_findings
                WHERE run_id = ?
                ORDER BY sheet_order ASC, sheet_id ASC
                """,
                (run_id,),
            ).fetchall()
        return [
            {
                "sheet_id": row["sheet_id"],
                "file_id": row["file_id"] or None,
                "filename": row["filename"],
                "sheet_no": row["sheet_no"] or None,
                "sheet_order": int(row["sheet_order"]),
                "sheet_title": row["sheet_title"],
                "page_type": row["page_type"],
                "page_type_confidence": float(row["page_type_confidence"]),
                "audit_role": row["audit_role"],
                "route_target": row["route_target"],
                "layout_summary": json.loads(row["layout_summary_json"] or "{}"),
                "structure_summary": json.loads(row["structure_summary_json"] or "{}"),
                "recognition_strategy": row["recognition_strategy"],
                "number_matching_strategy": row["number_matching_strategy"],
                "high_confidence_signals": json.loads(row["high_confidence_signals_json"] or "[]"),
                "open_questions": json.loads(row["open_questions_json"] or "[]"),
                "warnings": json.loads(row["warnings_json"] or "[]"),
            }
            for row in rows
        ]

    def update_issue_status(self, *, run_id: str, issue_id: str, status: str) -> dict[str, Any] | None:
        now = _now_iso()
        with self._connect() as conn:
            updated = conn.execute(
                f"""
                UPDATE issue_summaries
                SET status = ?
                WHERE run_id = ? AND issue_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})
                """,
                (status, run_id, issue_id, *_USER_VISIBLE_RULE_IDS),
            ).rowcount
            if not updated:
                return None
            conn.execute(
                """
                UPDATE runs
                SET updated_at = ?
                WHERE run_id = ?
                """,
                (now, run_id),
            )
            row = conn.execute(
                """
                SELECT *
                FROM issue_summaries
                WHERE run_id = ? AND issue_id = ?
                """,
                (run_id, issue_id),
            ).fetchone()
        if row is None:
            return None
        return _issue_row_to_summary(row)

    def purge_session(self, session_id: str) -> int:
        with self._connect() as conn:
            run_ids = [
                row["run_id"]
                for row in conn.execute(
                    "SELECT run_id FROM runs WHERE session_id = ?",
                    (session_id,),
                ).fetchall()
            ]
            conn.execute("DELETE FROM coverage_items WHERE run_id IN (SELECT run_id FROM runs WHERE session_id = ?)", (session_id,))
            conn.execute("DELETE FROM page_facts WHERE run_id IN (SELECT run_id FROM runs WHERE session_id = ?)", (session_id,))
            conn.execute("DELETE FROM preview_geometries WHERE run_id IN (SELECT run_id FROM runs WHERE session_id = ?)", (session_id,))
            conn.execute("DELETE FROM page_findings WHERE run_id IN (SELECT run_id FROM runs WHERE session_id = ?)", (session_id,))
            conn.execute("DELETE FROM issue_summaries WHERE run_id IN (SELECT run_id FROM runs WHERE session_id = ?)", (session_id,))
            conn.execute("DELETE FROM recent_projects WHERE json_extract(payload_json, '$.session_id') = ?", (session_id,))
            deleted = conn.execute("DELETE FROM runs WHERE session_id = ?", (session_id,)).rowcount
        return int(deleted or len(run_ids))

    def list_runs_for_project(self, project_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM runs
                WHERE project_id = ?
                ORDER BY created_at DESC, run_id DESC
                """,
                (project_id,),
            ).fetchall()
        return [_row_to_run(row) for row in rows]

    def list_all_runs(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT *
                FROM runs
                ORDER BY created_at DESC, run_id DESC
                """
            ).fetchall()
        return [_row_to_run(row) for row in rows]

    def purge_project(self, project_id: str) -> int:
        with self._connect() as conn:
            conn.execute("""DELETE FROM coverage_reviews WHERE project_key IN (
                SELECT json_extract(payload_json,'$.coverage_project_key') FROM recent_projects WHERE project_id=?
            )""", (project_id,))
            conn.execute("DELETE FROM recent_projects WHERE project_id = ?", (project_id,))
            run_ids = [
                row["run_id"]
                for row in conn.execute(
                    "SELECT run_id FROM runs WHERE project_id = ?",
                    (project_id,),
                ).fetchall()
            ]
            if not run_ids:
                return 0
            placeholders = ",".join("?" for _ in run_ids)
            conn.execute(f"DELETE FROM coverage_items WHERE run_id IN ({placeholders})", run_ids)
            conn.execute(f"DELETE FROM page_facts WHERE run_id IN ({placeholders})", run_ids)
            conn.execute(f"DELETE FROM preview_geometries WHERE run_id IN ({placeholders})", run_ids)
            conn.execute(f"DELETE FROM page_findings WHERE run_id IN ({placeholders})", run_ids)
            conn.execute(f"DELETE FROM issue_summaries WHERE run_id IN ({placeholders})", run_ids)
            deleted = conn.execute(
                f"DELETE FROM runs WHERE run_id IN ({placeholders})",
                run_ids,
            ).rowcount
        return int(deleted or len(run_ids))

    def update_run_artifact_dir(self, *, run_id: str, artifact_dir: str) -> None:
        now = _now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET artifact_dir = ?, updated_at = ?
                WHERE run_id = ?
                """,
                (artifact_dir, now, run_id),
            )

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(coverage_review.SCHEMA)
            if not any(row[1] == "replay" for row in conn.execute("PRAGMA table_info(coverage_items)")):
                conn.execute("ALTER TABLE coverage_items ADD COLUMN replay TEXT")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS recent_projects (
                    project_id TEXT PRIMARY KEY, updated_at TEXT NOT NULL, payload_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS desktop_schema (key TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS page_facts (
                    run_id TEXT PRIMARY KEY, project_root TEXT NOT NULL, facts_blob BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    project_name TEXT NOT NULL,
                    input_root TEXT NOT NULL,
                    artifact_dir TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    sheet_count INTEGER NOT NULL,
                    pair_count INTEGER NOT NULL,
                    issue_count INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL,
                    series_chains_json TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_runs_project_id_updated_at
                ON runs(project_id, updated_at DESC);

                CREATE INDEX IF NOT EXISTS idx_runs_project_id_created_at_run_id
                ON runs(project_id, created_at DESC, run_id DESC);

                CREATE INDEX IF NOT EXISTS idx_runs_session_id
                ON runs(session_id);

                CREATE TABLE IF NOT EXISTS issue_summaries (
                    run_id TEXT NOT NULL,
                    issue_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    issue_type TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    explanation TEXT NOT NULL DEFAULT '',
                    recommended_action TEXT NOT NULL DEFAULT '',
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    sheet_id TEXT NOT NULL DEFAULT '',
                    file_id TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL,
                    sheet_no TEXT NOT NULL,
                    line_group_id TEXT NOT NULL DEFAULT '',
                    left_value TEXT NOT NULL,
                    right_value TEXT NOT NULL,
                    primary_pair_id TEXT NOT NULL DEFAULT '',
                    one_to_many_classification TEXT NOT NULL DEFAULT '',
                    handling_class TEXT NOT NULL DEFAULT '',
                    evidence_json TEXT NOT NULL,
                    evidence_refs_json TEXT NOT NULL DEFAULT '[]',
                    related_pair_ids_json TEXT NOT NULL DEFAULT '[]',
                    sheet_ids_json TEXT NOT NULL DEFAULT '[]',
                    values_json TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (run_id, issue_id)
                );

                CREATE TABLE IF NOT EXISTS diagnostic_summaries (
                    run_id TEXT NOT NULL,
                    diagnostic_id TEXT NOT NULL,
                    rule_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, diagnostic_id)
                );
                CREATE INDEX IF NOT EXISTS idx_diagnostic_summaries_run_rule
                ON diagnostic_summaries(run_id, rule_id);

                CREATE TABLE IF NOT EXISTS page_findings (
                    run_id TEXT NOT NULL,
                    sheet_id TEXT NOT NULL,
                    file_id TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL,
                    sheet_no TEXT NOT NULL DEFAULT '',
                    sheet_order INTEGER NOT NULL DEFAULT 0,
                    sheet_title TEXT NOT NULL DEFAULT '',
                    page_type TEXT NOT NULL DEFAULT '',
                    page_type_confidence REAL NOT NULL DEFAULT 0.0,
                    audit_role TEXT NOT NULL DEFAULT '',
                    route_target TEXT NOT NULL DEFAULT '',
                    layout_summary_json TEXT NOT NULL DEFAULT '{}',
                    structure_summary_json TEXT NOT NULL DEFAULT '{}',
                    recognition_strategy TEXT NOT NULL DEFAULT '',
                    number_matching_strategy TEXT NOT NULL DEFAULT '',
                    high_confidence_signals_json TEXT NOT NULL DEFAULT '[]',
                    open_questions_json TEXT NOT NULL DEFAULT '[]',
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    PRIMARY KEY (run_id, sheet_id)
                );

                CREATE TABLE IF NOT EXISTS preview_geometries (
                    run_id TEXT NOT NULL,
                    sheet_id TEXT NOT NULL,
                    schema_version INTEGER NOT NULL DEFAULT 1,
                    geometry_blob BLOB NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, sheet_id)
                );

                CREATE INDEX IF NOT EXISTS idx_preview_geometries_run_id
                ON preview_geometries(run_id);
                """
            )
            run_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()
            }
            if "series_chains_json" not in run_columns:
                conn.execute("ALTER TABLE runs ADD COLUMN series_chains_json TEXT")
            _ensure_issue_summary_columns(conn)
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_issue_summaries_run_severity
                ON issue_summaries(run_id, severity);
                CREATE INDEX IF NOT EXISTS idx_issue_summaries_run_rule
                ON issue_summaries(run_id, rule_id);
                CREATE INDEX IF NOT EXISTS idx_issue_summaries_run_status
                ON issue_summaries(run_id, status);
                CREATE INDEX IF NOT EXISTS idx_issue_summaries_run_triage
                ON issue_summaries(run_id, one_to_many_classification);
                CREATE INDEX IF NOT EXISTS idx_issue_summaries_run_handling
                ON issue_summaries(run_id, handling_class);
                """
            )

            if conn.execute("SELECT 1 FROM desktop_schema WHERE key='single_snapshot_v2'").fetchone() is None:
                for row in conn.execute("SELECT * FROM runs ORDER BY created_at, run_id").fetchall():
                    payload = {k: row[k] for k in ("run_id", "session_id", "project_id", "project_name", "input_root",
                        "artifact_dir", "updated_at", "status", "sheet_count", "pair_count", "issue_count")}
                    self._remember_recent(conn, payload)
                latest = conn.execute("""SELECT session_id FROM runs GROUP BY session_id
                    HAVING COUNT(*) = SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AND MIN(sheet_count)>0
                    ORDER BY MAX(created_at) DESC, MAX(run_id) DESC LIMIT 1""").fetchone()
                self._retain_session(conn, latest["session_id"] if latest else None)
                conn.execute("INSERT INTO desktop_schema VALUES ('single_snapshot_v2')")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        _register_sqlite_functions(conn)
        return conn

    @staticmethod
    def _load_issue_metadata_conn(conn: sqlite3.Connection, *, run_id: str) -> dict[str, Any]:
        _register_sqlite_functions(conn)
        stats = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), 0) AS open_count,
                COALESCE(SUM(CASE
                    WHEN status = 'open' AND (
                        LOWER(severity) IN ('critical', 'error', 'high', 'major')
                        OR ({_HANDLING_CLASS_SQL}) = 'error'
                    ) THEN 1 ELSE 0 END), 0) AS serious_open_count,
                COALESCE(SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END), 0) AS resolved_count,
                COALESCE(SUM(CASE WHEN ({_HANDLING_CLASS_SQL}) = 'error' THEN 1 ELSE 0 END), 0) AS error_count,
                COALESCE(SUM(CASE WHEN ({_HANDLING_CLASS_SQL}) = 'warning' THEN 1 ELSE 0 END), 0) AS warning_count,
                COALESCE(SUM(CASE WHEN ({_HANDLING_CLASS_SQL}) = 'review' THEN 1 ELSE 0 END), 0) AS review_count,
                COUNT(DISTINCT COALESCE(
                    NULLIF(CASE WHEN json_valid(evidence_json)
                        THEN json_extract(evidence_json, '$.review_group_id') END, ''),
                    issue_id
                )) AS group_count
            FROM issue_summaries
            WHERE run_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})
            """,
            (run_id, *_USER_VISIBLE_RULE_IDS),
        ).fetchone()

        def distinct_values(column: str) -> list[str]:
            value_sql = (
                f"({_TRIAGE_CLASS_SQL})"
                if column == "one_to_many_classification"
                else column
            )
            rows = conn.execute(
                f"""
                SELECT DISTINCT {value_sql} AS value
                FROM issue_summaries
                WHERE run_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})
                  AND TRIM(COALESCE({value_sql}, '')) <> ''
                ORDER BY value ASC
                """,
                (run_id, *_USER_VISIBLE_RULE_IDS),
            ).fetchall()
            return [str(item["value"]) for item in rows]

        return {
            "issue_stats": {
                "total": int(stats["total"]),
                "open_count": int(stats["open_count"]),
                "serious_open_count": int(stats["serious_open_count"]),
                "resolved_count": int(stats["resolved_count"]),
                "error_count": int(stats["error_count"]),
                "warning_count": int(stats["warning_count"]),
                "review_count": int(stats["review_count"]),
                "group_count": int(stats["group_count"]),
            },
            "filter_options": {
                "severities": distinct_values("severity"),
                "rules": distinct_values("rule_id"),
                "statuses": distinct_values("status"),
                "triages": distinct_values("one_to_many_classification"),
            },
        }

    @staticmethod
    def _select_run_row(
        conn: sqlite3.Connection,
        *,
        project_id: str,
        run_id: str | None,
    ) -> sqlite3.Row | None:
        if run_id is None:
            return conn.execute(
                """
                SELECT *
                FROM runs
                WHERE project_id = ?
                ORDER BY created_at DESC, run_id DESC
                LIMIT 1
                """,
                (project_id,),
            ).fetchone()
        return conn.execute(
            """
            SELECT *
            FROM runs
            WHERE project_id = ? AND run_id = ?
            LIMIT 1
            """,
            (project_id, run_id),
        ).fetchone()

    @staticmethod
    def _list_issue_summaries_page_conn(
        conn: sqlite3.Connection,
        *,
        run_id: str,
        limit: int,
        offset: int,
        filters: IssueQueryFilters | None = None,
    ) -> tuple[int, list[sqlite3.Row]]:
        _register_sqlite_functions(conn)
        where_sql, params = _issue_query_where(run_id, filters)
        total_row = conn.execute(
            f"SELECT COUNT(*) FROM issue_summaries WHERE {where_sql}",
            params,
        ).fetchone()
        total = int(total_row[0]) if total_row is not None else 0
        rows = conn.execute(
            f"""
            SELECT *
            FROM issue_summaries
            WHERE {where_sql}
            ORDER BY
                CASE ({_HANDLING_CLASS_SQL})
                    WHEN 'error' THEN 0
                    WHEN 'warning' THEN 1
                    ELSE 2
                END,
                CASE WHEN status = 'open' THEN 0 ELSE 1 END,
                CASE severity
                    WHEN 'critical' THEN 0
                    WHEN 'error' THEN 0
                    WHEN 'high' THEN 0
                    WHEN 'major' THEN 1
                    WHEN 'medium' THEN 1
                    WHEN 'warning' THEN 1
                    WHEN 'warn' THEN 1
                    WHEN 'minor' THEN 2
                    WHEN 'low' THEN 2
                    WHEN 'info' THEN 2
                    WHEN 'review' THEN 3
                    ELSE 9
                END,
                CAST(COALESCE(CASE WHEN json_valid(evidence_json)
                    THEN json_extract(evidence_json, '$.review_group_size') END, 1) AS INTEGER) DESC,
                COALESCE(NULLIF(CASE WHEN json_valid(evidence_json)
                    THEN json_extract(evidence_json, '$.review_group_id') END, ''), issue_id) ASC,
                sheet_no ASC,
                title ASC,
                issue_id ASC
            LIMIT ? OFFSET ?
            """,
            (*params, limit, offset),
        ).fetchall()
        return total, rows


_TRIAGE_CLASS_SQL = """
TRIM(COALESCE(
    NULLIF(TRIM(one_to_many_classification), ''),
    NULLIF(TRIM(CASE WHEN json_valid(evidence_json)
        THEN json_extract(evidence_json, '$.one_to_many_classification') END), ''),
    NULLIF(TRIM(CASE WHEN json_valid(evidence_json)
        THEN json_extract(evidence_json, '$.many_to_one_classification') END), ''),
    ''
))
""".strip()

_HANDLING_CLASS_SQL = """
CASE
    WHEN LOWER(TRIM(handling_class)) IN ('error', 'warning', 'review')
        THEN LOWER(TRIM(handling_class))
    ELSE dwg_issue_handling_class(
        rule_id, severity, confidence, evidence_json, one_to_many_classification
    )
END
""".strip()


def _issue_query_where(run_id: str, filters: IssueQueryFilters | None) -> tuple[str, tuple[Any, ...]]:
    filters = filters or IssueQueryFilters()
    clauses = [f"run_id = ? AND rule_id IN ({_USER_VISIBLE_RULES_SQL})"]
    params: list[Any] = [run_id, *_USER_VISIBLE_RULE_IDS]

    for column, value in (
        ("severity", filters.severity),
        ("rule_id", filters.rule_id),
        ("status", filters.status),
    ):
        normalized = _normalize_issue_filter(value)
        if normalized is not None:
            clauses.append(f"{column} = ?")
            params.append(normalized)

    triage = _normalize_issue_filter(filters.triage)
    if triage is not None:
        clauses.append(f"({_TRIAGE_CLASS_SQL}) = ?")
        params.append(triage)

    handling = _normalize_issue_filter(filters.handling)
    if handling is not None:
        clauses.append(f"({_HANDLING_CLASS_SQL}) = ?")
        params.append(handling.lower())

    search = _normalize_issue_filter(filters.search, all_is_none=False)
    if search is not None:
        searchable = " || ' ' || ".join(
            f"COALESCE({column}, '')"
            for column in (
                "title",
                "summary",
                "explanation",
                "recommended_action",
                "filename",
                "sheet_no",
                "left_value",
                "right_value",
                "rule_id",
                "issue_type",
                "severity",
                "status",
                "one_to_many_classification",
                "evidence_json",
                "values_json",
            )
        )
        clauses.append(f"LOWER({searchable}) LIKE ? ESCAPE '\\'")
        params.append(f"%{_escape_like(search.lower())}%")
    return " AND ".join(clauses), tuple(params)


def _normalize_issue_filter(value: str | None, *, all_is_none: bool = True) -> str | None:
    normalized = str(value or "").strip()
    return None if not normalized or (all_is_none and normalized.lower() == "all") else normalized


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _register_sqlite_functions(conn: sqlite3.Connection) -> None:
    conn.create_function(
        "dwg_issue_handling_class",
        5,
        _sqlite_issue_handling_class,
        deterministic=True,
    )


def _sqlite_issue_handling_class(
    rule_id: object,
    severity: object,
    confidence: object,
    evidence_json: object,
    triage: object,
) -> str:
    return _derive_issue_handling_class(
        rule_id=str(rule_id or ""),
        severity=str(severity or ""),
        confidence=float(confidence or 0.0),
        evidence=_parse_evidence_json(evidence_json),
        triage=str(triage or ""),
    )


def _derive_issue_handling_class(
    *,
    rule_id: str,
    severity: str,
    confidence: float,
    evidence: dict[str, Any],
    triage: str,
    explicit: str = "",
) -> str:
    direct = str(explicit or evidence.get("handling_class") or "").strip().lower()
    if direct in {"error", "warning", "review"}:
        return direct
    merged_evidence = dict(evidence)
    if triage.strip() and not (
        str(merged_evidence.get("one_to_many_classification") or "").strip()
        or str(merged_evidence.get("many_to_one_classification") or "").strip()
    ):
        merged_evidence["one_to_many_classification"] = triage.strip()

    from dwg_audit.audit.issue_triage import summarize_handling

    return next(
        (
            key
            for key, count in summarize_handling(
                [
                    {
                        "rule_id": rule_id,
                        "severity": severity,
                        "confidence": confidence,
                        "evidence": merged_evidence,
                    }
                ]
            ).items()
            if key != "other" and count
        ),
        "review",
    )


def _parse_evidence_json(value: object) -> dict[str, Any]:
    try:
        parsed = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _issue_row_to_summary(row: sqlite3.Row) -> dict[str, Any]:
    evidence = _parse_evidence_json(row["evidence_json"])
    handling_class = _derive_issue_handling_class(
        rule_id=str(row["rule_id"] or ""),
        severity=str(row["severity"] or ""),
        confidence=float(row["confidence"] or 0.0),
        evidence=evidence,
        triage=str(row["one_to_many_classification"] or ""),
        explicit=str(row["handling_class"] or ""),
    )
    if str(evidence.get("handling_class") or "").strip().lower() not in {
        "error",
        "warning",
        "review",
    }:
        evidence = {
            **evidence,
            "handling_class": handling_class,
            "handling_label": {
                "error": "确定性错误",
                "warning": "可能有错误",
                "review": "须人工校验",
            }.get(handling_class, "须人工校验"),
        }
    summary = {
        "issue_id": row["issue_id"],
        "rule_id": row["rule_id"],
        "issue_type": row["issue_type"] or row["rule_id"],
        "title": row["title"],
        "summary": row["summary"],
        "explanation": row["explanation"],
        "recommended_action": row["recommended_action"],
        "severity": row["severity"],
        "status": row["status"],
        "confidence": float(row["confidence"]),
        "sheet_id": row["sheet_id"] or None,
        "file_id": row["file_id"] or None,
        "filename": row["filename"],
        "sheet_no": row["sheet_no"],
        "line_group_id": row["line_group_id"] or None,
        "left_value": row["left_value"] or None,
        "right_value": row["right_value"] or None,
        "primary_pair_id": row["primary_pair_id"] or None,
        "one_to_many_classification": row["one_to_many_classification"] or None,
        "handling_class": handling_class or evidence.get("handling_class") or "review",
        "handling_label": evidence.get("handling_label")
        or {
            "error": "确定性错误",
            "warning": "可能有错误",
            "review": "须人工校验",
        }.get(handling_class, "须人工校验"),
        "review_group_id": evidence.get("review_group_id") or row["issue_id"],
        "review_group_label": evidence.get("review_group_label") or row["title"],
        "review_group_size": int(evidence.get("review_group_size") or 1),
        "issue_family": evidence.get("issue_family") or row["title"],
        "evidence": evidence,
        "evidence_refs": json.loads(row["evidence_refs_json"] or "[]"),
        "related_pair_ids": json.loads(row["related_pair_ids_json"] or "[]"),
        "sheet_ids": json.loads(row["sheet_ids_json"] or "[]"),
        "values": json.loads(row["values_json"] or "[]"),
    }
    # Results stored before locations existed are normalized from their refs; DB rows are unchanged.
    summary["locations"] = derive_locations_from_refs(summary)
    summary.update(terminal_block_overlap_wording(summary["rule_id"], evidence))
    return summary


def _row_to_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "run_id": row["run_id"],
        "session_id": row["session_id"],
        "project_id": row["project_id"],
        "project_name": row["project_name"],
        "input_root": row["input_root"],
        "artifact_dir": row["artifact_dir"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "status": row["status"],
        "sheet_count": int(row["sheet_count"]),
        "pair_count": int(row["pair_count"]),
        "issue_count": int(row["issue_count"]),
        "metadata": json.loads(row["metadata_json"] or "{}"),
    }


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _ensure_issue_summary_columns(conn: sqlite3.Connection) -> None:
    existing = {
        row["name"]
        for row in conn.execute("PRAGMA table_info(issue_summaries)").fetchall()
    }
    required = {
        "issue_type": "TEXT NOT NULL DEFAULT ''",
        "summary": "TEXT NOT NULL DEFAULT ''",
        "explanation": "TEXT NOT NULL DEFAULT ''",
        "recommended_action": "TEXT NOT NULL DEFAULT ''",
        "sheet_id": "TEXT NOT NULL DEFAULT ''",
        "file_id": "TEXT NOT NULL DEFAULT ''",
        "line_group_id": "TEXT NOT NULL DEFAULT ''",
        "primary_pair_id": "TEXT NOT NULL DEFAULT ''",
        "one_to_many_classification": "TEXT NOT NULL DEFAULT ''",
        "handling_class": "TEXT NOT NULL DEFAULT ''",
        "evidence_refs_json": "TEXT NOT NULL DEFAULT '[]'",
        "related_pair_ids_json": "TEXT NOT NULL DEFAULT '[]'",
        "sheet_ids_json": "TEXT NOT NULL DEFAULT '[]'",
        "values_json": "TEXT NOT NULL DEFAULT '[]'",
    }
    for column, definition in required.items():
        if column in existing:
            continue
        conn.execute(f"ALTER TABLE issue_summaries ADD COLUMN {column} {definition}")
