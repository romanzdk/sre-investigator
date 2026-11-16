"""SQLite store for sanitized runs, evidence, tool-call metadata and reports.

SQLite gives no encryption, access control or guaranteed secure deletion; see docs/data-policy.md.
"""

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sre_investigator.models import Conclusion, Evidence, InvestigationScope, RunStatus

MIGRATIONS = [
    """
    CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        conclusion TEXT,
        termination TEXT,
        source_mode TEXT NOT NULL,
        model_mode TEXT NOT NULL,
        project_id INTEGER NOT NULL,
        pipeline_id INTEGER NOT NULL,
        scope_json TEXT NOT NULL,
        versions_json TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT
    );
    CREATE TABLE evidence (
        evidence_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        tool TEXT NOT NULL,
        source_ref TEXT NOT NULL,
        ref_url TEXT,
        source_time TEXT,
        observed_at TEXT NOT NULL,
        status TEXT NOT NULL,
        content TEXT,
        detail TEXT,
        truncated INTEGER NOT NULL,
        redactions INTEGER NOT NULL,
        policy_version TEXT NOT NULL
    );
    CREATE TABLE tool_calls (
        id INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        tool TEXT NOT NULL,
        status TEXT NOT NULL,
        duration_ms INTEGER NOT NULL,
        at TEXT NOT NULL
    );
    CREATE TABLE reports (
        run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
        json TEXT NOT NULL,
        markdown TEXT NOT NULL
    );
    CREATE INDEX evidence_run ON evidence(run_id);
    CREATE INDEX tool_calls_run ON tool_calls(run_id);
    """,
]
SCHEMA_VERSION = len(MIGRATIONS)


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat() if t else None


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
        os.chmod(path, 0o600)
        self._db = sqlite3.connect(path)
        self._db.row_factory = sqlite3.Row
        try:
            self._db.execute("PRAGMA foreign_keys = ON")
            self._db.execute("PRAGMA secure_delete = ON")
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    def _migrate(self) -> None:
        if self.schema_version() == SCHEMA_VERSION:
            return
        self._db.execute("BEGIN IMMEDIATE")
        try:
            current = self.schema_version()
            if current > SCHEMA_VERSION:
                raise RuntimeError(f"database schema v{current} is newer than this app (v{SCHEMA_VERSION})")
            for version, sql in enumerate(MIGRATIONS[current:], start=current + 1):
                for statement in filter(str.strip, sql.split(";")):
                    self._db.execute(statement)
                self._db.execute(f"PRAGMA user_version = {version}")
            self._db.execute("COMMIT")
        except BaseException:
            self._db.execute("ROLLBACK")
            raise

    def schema_version(self) -> int:
        version: int = self._db.execute("PRAGMA user_version").fetchone()[0]
        return version

    def close(self) -> None:
        self._db.close()

    def start_run(self, scope: InvestigationScope, versions: dict[str, str], started_at: datetime) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO runs (id, status, source_mode, model_mode, project_id, pipeline_id,"
                " scope_json, versions_json, started_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    scope.investigation_id,
                    RunStatus.RUNNING.value,
                    scope.source_mode,
                    scope.model_mode,
                    scope.project_id,
                    scope.pipeline_id,
                    scope.model_dump_json(),
                    json.dumps(versions),
                    _iso(started_at),
                ),
            )

    def add_evidence(self, ev: Evidence) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO evidence (evidence_id, run_id, tool, source_ref, ref_url, source_time,"
                " observed_at, status, content, detail, truncated, redactions, policy_version)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ev.evidence_id,
                    ev.investigation_id,
                    ev.tool,
                    ev.source_ref,
                    ev.ref_url,
                    _iso(ev.source_time),
                    _iso(ev.observed_at),
                    ev.status.value,
                    ev.content,
                    ev.detail,
                    int(ev.truncated),
                    ev.redactions,
                    ev.policy_version,
                ),
            )

    def add_tool_call(self, run_id: str, tool: str, status: str, duration_ms: int, at: datetime) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO tool_calls (run_id, tool, status, duration_ms, at) VALUES (?, ?, ?, ?, ?)",
                (run_id, tool, status, duration_ms, _iso(at)),
            )

    def finish_run(
        self,
        run_id: str,
        status: RunStatus,
        conclusion: Conclusion,
        termination: str,
        report_json: str,
        report_md: str,
        finished_at: datetime,
    ) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO reports (run_id, json, markdown) VALUES (?, ?, ?)",
                (run_id, report_json, report_md),
            )
            self._db.execute(
                "UPDATE runs SET status = ?, conclusion = ?, termination = ?, finished_at = ? WHERE id = ?",
                (status.value, conclusion.value, termination, _iso(finished_at), run_id),
            )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_report(self, run_id: str) -> dict[str, Any] | None:
        row = self._db.execute("SELECT * FROM reports WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def get_evidence(self, run_id: str, evidence_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM evidence WHERE run_id = ? AND evidence_id = ?", (run_id, evidence_id)
        ).fetchone()
        return dict(row) if row else None

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT id, status, conclusion, source_mode, model_mode, project_id, pipeline_id, started_at,"
            " finished_at FROM runs ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def dump(self, table: str) -> list[dict[str, Any]]:
        if table not in {"runs", "evidence", "tool_calls", "reports"}:
            raise ValueError(table)
        return [dict(r) for r in self._db.execute(f"SELECT * FROM {table}").fetchall()]  # noqa: S608

    def purge(self, older_than: timedelta, now: datetime | None = None) -> int:
        cutoff = _iso((now or datetime.now(UTC)) - older_than)
        with self._db:
            cur = self._db.execute("DELETE FROM runs WHERE started_at < ?", (cutoff,))
        return cur.rowcount

    def vacuum(self) -> bool:
        try:
            self._db.execute("VACUUM")
        except sqlite3.OperationalError:
            return False
        return True
