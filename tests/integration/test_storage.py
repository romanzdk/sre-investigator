import json
import stat
from datetime import UTC, datetime, timedelta

import pytest

from sre_investigator.models import (
    Conclusion,
    Evidence,
    EvidenceStatus,
    InvestigationScope,
    RunStatus,
)
from sre_investigator.storage import SCHEMA_VERSION, Store
from sre_investigator.tracing import JsonlTraceSink, purge_trace

NOW = datetime(2026, 3, 10, 9, 0, tzinfo=UTC)


def scope(run_id):
    return InvestigationScope(
        investigation_id=run_id,
        project_id=101,
        pipeline_id=5001,
        services=("orders-etl",),
        allowed_tools=frozenset({"get_pipeline_context"}),
        time_until=NOW,
        source_mode="fixtures",
        model_mode="scripted-fake",
    )


def evidence(run_id, n=1):
    return Evidence(
        evidence_id=f"ev-{run_id}-{n}",
        investigation_id=run_id,
        tool="get_pipeline_context",
        source_ref="project/101/pipelines/5001",
        observed_at=NOW,
        status=EvidenceStatus.OK,
        content="{}",
        policy_version="sanitize-v1",
    )


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "var" / "db.sqlite3")


def test_schema_is_versioned_and_file_is_private(store, tmp_path):
    assert store.schema_version() == SCHEMA_VERSION
    mode = stat.S_IMODE((tmp_path / "var" / "db.sqlite3").stat().st_mode)
    assert mode == 0o600


def test_reopening_keeps_data(tmp_path):
    Store(tmp_path / "db.sqlite3").start_run(scope("r1"), {"app": "0.1.0"}, NOW)
    assert Store(tmp_path / "db.sqlite3").get_run("r1")["status"] == "running"


def test_interrupted_run_stays_running_not_completed(store):
    store.start_run(scope("r1"), {"app": "0.1.0"}, NOW)
    store.add_evidence(evidence("r1"))
    run = store.get_run("r1")
    assert run["status"] == RunStatus.RUNNING
    assert run["finished_at"] is None


def test_finish_run_stores_report(store):
    store.start_run(scope("r1"), {}, NOW)
    store.finish_run("r1", RunStatus.COMPLETED, Conclusion.INCONCLUSIVE, "finished", '{"a": 1}', "# r", NOW)
    run = store.get_run("r1")
    assert run["status"] == "completed" and run["conclusion"] == "inconclusive"
    assert json.loads(store.get_report("r1")["json"]) == {"a": 1}


def test_evidence_is_bound_to_its_run(store):
    store.start_run(scope("r1"), {}, NOW)
    store.start_run(scope("r2"), {}, NOW)
    store.add_evidence(evidence("r1"))
    assert store.get_evidence("r1", "ev-r1-1") is not None
    assert store.get_evidence("r2", "ev-r1-1") is None


def test_evidence_for_unknown_run_is_rejected(store):
    with pytest.raises(Exception, match="FOREIGN KEY"):
        store.add_evidence(evidence("nope"))


def test_purge_removes_old_runs_with_evidence(store):
    store.start_run(scope("old"), {}, NOW - timedelta(days=30))
    store.add_evidence(evidence("old"))
    store.start_run(scope("new"), {}, NOW)
    assert store.purge(timedelta(days=14), now=NOW) == 1
    assert store.get_run("old") is None and store.get_evidence("old", "ev-old-1") is None
    assert store.get_run("new") is not None


def test_trace_accepts_only_metadata_keys(tmp_path):
    sink = JsonlTraceSink(tmp_path / "t.jsonl")
    sink.emit("tool_call", run_id="r1", tool="get_runbook", status="ok", duration_ms=3)
    with pytest.raises(ValueError, match="prompt"):
        sink.emit("model_call", run_id="r1", prompt="full prompt text")
    with pytest.raises(ValueError, match="scalar"):
        sink.emit("tool_call", run_id="r1", status={"nested": "x"})
    lines = (tmp_path / "t.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["tool"] == "get_runbook"
    assert stat.S_IMODE((tmp_path / "t.jsonl").stat().st_mode) == 0o600


def test_trace_purge_drops_old_lines(tmp_path):
    path = tmp_path / "t.jsonl"
    sink = JsonlTraceSink(path, now=lambda: NOW - timedelta(days=30))
    sink.emit("run_started", run_id="old")
    JsonlTraceSink(path, now=lambda: NOW).emit("run_started", run_id="new")
    assert purge_trace(path, NOW - timedelta(days=14)) == 1
    assert [json.loads(x)["run_id"] for x in path.read_text().splitlines()] == ["new"]


def test_newer_schema_is_refused(tmp_path):
    import sqlite3

    path = tmp_path / "db.sqlite3"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(RuntimeError, match="newer"):
        Store(path)


def test_secure_delete_is_on(store):
    assert store._db.execute("PRAGMA secure_delete").fetchone()[0] == 1


def test_report_is_written_once(store):
    store.start_run(scope("r1"), {}, NOW)
    store.finish_run("r1", RunStatus.COMPLETED, Conclusion.INCONCLUSIVE, "x", "{}", "#", NOW)
    with pytest.raises(Exception, match="UNIQUE"):
        store.finish_run("r1", RunStatus.FAILED, Conclusion.NOT_EVALUATED, "x", "{}", "#", NOW)
