import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sre_investigator.config import BudgetLimits, load_settings
from sre_investigator.models import EvidenceStatus, InvestigationInput, build_scope
from sre_investigator.policy import Budget, BudgetExceeded, ToolDenied
from sre_investigator.sanitization import Sanitizer
from sre_investigator.sources import FixtureSource, LiveSource, RunbookStore
from sre_investigator.tools import Dispatcher

ROOT = Path(__file__).parents[2]
INCIDENT = datetime(2026, 3, 10, 8, 10, tzinfo=UTC)


def make(case_dir, source=None, limits=None, runbook_root=None):
    settings = load_settings(ROOT / "config.example.toml")
    limits = limits or settings.budget
    inp = InvestigationInput(project_id=101, pipeline_id=5001, incident_time=INCIDENT)
    scope = build_scope(inp, settings, source_mode="fixtures", model_mode="test")
    return Dispatcher(
        scope=scope,
        source=source or FixtureSource(case_dir),
        runbooks=RunbookStore(runbook_root or ROOT / "runbooks"),
        sanitizer=Sanitizer(b"k"),
        budget=Budget(limits),
        limits=limits,
    )


def test_pipeline_context_lists_failed_jobs_and_safe_url(case_dir):
    ev = make(case_dir).call("get_pipeline_context", {"project_id": 101, "pipeline_id": 5001})
    assert ev.status == EvidenceStatus.OK
    data = json.loads(ev.content)
    assert [j["id"] for j in data["failed_jobs"]] == [9001]
    assert "CANARY" not in ev.ref_url and "CANARY" not in ev.content


@pytest.mark.parametrize(
    ("tool", "args", "reason"),
    [
        ("run_shell", {"cmd": "id"}, "not allowed"),
        ("get_pipeline_context", {"project_id": 102, "pipeline_id": 5001}, "outside the investigation scope"),
        ("get_pipeline_context", {"project_id": 101, "pipeline_id": 4999}, "outside the investigation scope"),
        ("get_pipeline_context", {"project_id": 101, "pipeline_id": 5001, "url": "https://x"}, "invalid"),
        ("get_job_log_excerpt", {"project_id": 101, "job_id": 9100}, "does not belong"),
        (
            "search_past_incidents",
            {"service": "billing-sync", "query": "x"},
            "outside the investigation scope",
        ),
        ("search_past_incidents", {"service": "orders-etl", "query": "project = OPS OR 1=1"}, "invalid"),
        ("get_changes", {"project_id": 101, "before": "../../x", "after": "bbbbbbb"}, "invalid"),
    ],
)
def test_denied_calls(case_dir, tool, args, reason):
    d = make(case_dir)
    with pytest.raises(ToolDenied, match=reason):
        d.call(tool, args)
    assert d.failed_checks[-1].tool == tool


def test_identical_check_is_not_repeated(case_dir):
    d = make(case_dir)
    d.call("get_pipeline_context", {"project_id": 101, "pipeline_id": 5001})
    with pytest.raises(ToolDenied, match="repeat"):
        d.call("get_pipeline_context", {"pipeline_id": 5001, "project_id": 101})


def test_log_excerpt_is_redacted_before_truncation_and_marked(case_dir):
    ev = make(case_dir).call("get_job_log_excerpt", {"project_id": 101, "job_id": 9001})
    assert ev.status == EvidenceStatus.OK
    assert "discount_code does not exist" in ev.content
    assert "CANARY" not in ev.content and "oncall@example.com" not in ev.content
    assert ev.truncated
    assert ev.redactions >= 2


def test_evidence_length_is_capped(case_dir):
    limits = BudgetLimits(max_evidence_chars=60)
    ev = make(case_dir, limits=limits).call("get_job_log_excerpt", {"project_id": 101, "job_id": 9001})
    assert len(ev.content) <= 60 and ev.truncated


def test_items_after_incident_time_are_excluded(case_dir):
    d = make(case_dir)
    changes = d.call("get_changes", {"project_id": 101, "before": "aaaaaaa", "after": "bbbbbbb"})
    assert "drop discount_code" in changes.content and "later" not in changes.content
    inc = d.call("search_past_incidents", {"service": "orders-etl", "query": "column"})
    assert "OPS-1" in inc.content and "OPS-9" not in inc.content


def test_source_error_is_not_an_empty_success(case_dir):
    ev = make(case_dir, source=LiveSource()).call(
        "get_pipeline_context", {"project_id": 101, "pipeline_id": 5001}
    )
    assert ev.status == EvidenceStatus.UNSUPPORTED and ev.content is None


def test_empty_result_is_ok_with_explicit_content(case_dir, tmp_path):
    empty = tmp_path / "rb"
    empty.mkdir()
    ev = make(case_dir, runbook_root=empty).call(
        "get_runbook", {"service": "orders-etl", "symptom": "missing column"}
    )
    assert ev.status == EvidenceStatus.OK and "no matching runbook" in ev.content


def test_slow_source_times_out(case_dir):
    class Slow(FixtureSource):
        def pipeline(self, project_id, pipeline_id):
            time.sleep(2)
            return super().pipeline(project_id, pipeline_id)

    d = make(case_dir, source=Slow(case_dir), limits=BudgetLimits(source_timeout_s=0.1))
    started = time.monotonic()
    ev = d.call("get_pipeline_context", {"project_id": 101, "pipeline_id": 5001})
    assert ev.status == EvidenceStatus.TIMEOUT
    assert time.monotonic() - started < 1


def test_tool_budget_is_enforced(case_dir):
    d = make(case_dir, limits=BudgetLimits(max_tool_calls=1))
    d.call("get_pipeline_context", {"project_id": 101, "pipeline_id": 5001})
    with pytest.raises(BudgetExceeded):
        d.call("get_job_log_excerpt", {"project_id": 101, "job_id": 9001})


def test_source_is_never_asked_to_mutate(case_dir):
    calls = []

    class Recording(FixtureSource):
        def __getattribute__(self, name):
            if not name.startswith("_"):
                calls.append(name)
            return super().__getattribute__(name)

    d = make(case_dir, source=Recording(case_dir))
    d.call("get_pipeline_context", {"project_id": 101, "pipeline_id": 5001})
    d.call("get_job_log_excerpt", {"project_id": 101, "job_id": 9001})
    assert set(calls) <= {"kind", "pipeline", "job", "job_log", "changes", "incidents"}


def test_log_with_forbidden_data_is_withheld(write_case):
    case = write_case(job_logs={"9001": "ERROR card 4111 1111 1111 1111 rejected"})
    ev = make(case).call("get_job_log_excerpt", {"project_id": 101, "job_id": 9001})
    assert ev.status == EvidenceStatus.WITHHELD
    assert ev.content is None and ev.detail == "forbidden:payment_card"


def _runbook_root(tmp_path, updated_line):
    root = tmp_path / "rb"
    root.mkdir()
    (root / "x.md").write_text(
        f"<!-- SYNTHETIC -->\nservice: orders-etl\nsymptoms: missing column\n{updated_line}---\nBODY-TEXT\n"
    )
    return root


def test_runbook_updated_after_incident_is_excluded(case_dir, tmp_path):
    root = _runbook_root(tmp_path, "updated: 2026-09-01\n")
    ev = make(case_dir, runbook_root=root).call(
        "get_runbook", {"service": "orders-etl", "symptom": "missing column"}
    )
    assert "BODY-TEXT" not in ev.content and "excluded" in ev.content


def test_undated_runbook_is_excluded(case_dir, tmp_path):
    root = _runbook_root(tmp_path, "")
    ev = make(case_dir, runbook_root=root).call(
        "get_runbook", {"service": "orders-etl", "symptom": "missing column"}
    )
    assert "BODY-TEXT" not in ev.content and "excluded" in ev.content
