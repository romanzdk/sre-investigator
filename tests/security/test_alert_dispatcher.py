import json
from pathlib import Path

import pytest

from sre_investigator.config import load_settings
from sre_investigator.models import EvidenceStatus, InvestigationInput, ScopeError, build_scope
from sre_investigator.policy import Budget, ToolDenied
from sre_investigator.sanitization import Sanitizer
from sre_investigator.sources import FixtureSource, LiveSource, RunbookStore
from sre_investigator.tools import Dispatcher

ROOT = Path(__file__).parents[2]
CASES = ROOT / "evals" / "alerts" / "cases"
POD = "orders-api-7c9d8f6b5-x2k4p"


def case_input(name):
    return InvestigationInput.model_validate(json.loads((CASES / name / "case.json").read_text())["input"])


def make(name, source=None):
    settings = load_settings(ROOT / "config.example.toml")
    scope = build_scope(case_input(name), settings, source_mode="fixtures", model_mode="test")
    return Dispatcher(
        scope=scope,
        source=source or FixtureSource(CASES / name),
        runbooks=RunbookStore(ROOT / "runbooks"),
        sanitizer=Sanitizer(b"k"),
        budget=Budget(settings.budget),
        limits=settings.budget,
    )


def test_alert_scope_comes_from_config_and_startsat():
    scope = make("a01-oom").scope
    assert (scope.namespace, scope.pod, scope.workload, scope.project_id) == (
        "orders--production",
        POD,
        "orders-api",
        103,
    )
    assert scope.time_until.isoformat() == "2026-04-02T10:00:00+00:00"
    assert "get_pod_status" in scope.allowed_tools and "get_pipeline_context" not in scope.allowed_tools


@pytest.mark.parametrize(
    "labels",
    [
        {"namespace": "payments--production", "pod": "payments-api-0"},
        {"namespace": "orders--production", "pod": "billing-api-0"},
        {"namespace": "orders--production", "pod": "orders-api"},
        {"namespace": "orders--production"},
        {"namespace": "../etc", "pod": POD},
    ],
)
def test_alerts_outside_the_config_are_blocked(labels):
    inp = InvestigationInput.model_validate({"alert": {"labels": labels, "startsAt": "2026-04-02T10:00:00Z"}})
    with pytest.raises(ScopeError):
        build_scope(inp, load_settings(ROOT / "config.example.toml"), source_mode="fixtures", model_mode="t")


def test_input_is_either_a_pipeline_or_an_alert():
    alert = {"labels": {}, "startsAt": "2026-04-02T10:00:00Z"}
    with pytest.raises(ValueError, match="not both"):
        InvestigationInput.model_validate({"alert": alert, "project_id": 1})
    with pytest.raises(ValueError, match="needs project_id"):
        InvestigationInput.model_validate({"incident_time": "2026-04-02T10:00:00Z"})


@pytest.mark.parametrize(
    ("tool", "args", "reason"),
    [
        ("get_pod_status", {"pod": "payments-api-0"}, "outside the investigation scope"),
        (
            "get_previous_logs",
            {"pod": "orders-api-other", "container": "app"},
            "outside the investigation scope",
        ),
        ("get_rollout", {"workload": "payments-api"}, "outside the investigation scope"),
        ("get_metric", {"pod": POD, "name": "up{job=~'.+'}"}, "invalid"),
        ("get_previous_logs", {"pod": POD, "container": "../app"}, "invalid"),
        ("get_pipeline_context", {"project_id": 103, "pipeline_id": 0}, "not allowed"),
        ("get_job_log_excerpt", {"project_id": 103, "job_id": 1}, "not allowed"),
    ],
)
def test_denied_alert_calls(tool, args, reason):
    d = make("a01-oom")
    with pytest.raises(ToolDenied, match=reason):
        d.call(tool, args)
    assert d.evidence == {}


def test_pipeline_runs_cannot_use_pod_tools():
    settings = load_settings(ROOT / "config.example.toml")
    inp = InvestigationInput(project_id=101, pipeline_id=5001, incident_time="2026-03-10T08:10:00Z")
    scope = build_scope(inp, settings, source_mode="fixtures", model_mode="test")
    assert not scope.allowed_tools & {"get_pod_status", "get_previous_logs", "get_metric"}


def test_events_and_rollouts_after_the_alert_are_not_shown():
    d = make("a10-future-info")
    events = d.call("get_pod_events", {"pod": POD})
    rollout = d.call("get_rollout", {"workload": "orders-api"})
    for ev in (events, rollout):
        assert ev.status == EvidenceStatus.OK
        assert "FUTURELEAK" not in ev.content and "revision 9" not in ev.content
    assert "1 event(s) undated or after the alert excluded" in events.content
    assert "revision 8" in rollout.content


def test_termination_after_the_alert_is_excluded(tmp_path):
    case = json.loads((CASES / "a01-oom" / "case.json").read_text())
    case["kubernetes"]["pod"]["containers"][0]["last_state"]["finished_at"] = "2026-04-02T10:30:00+00:00"
    (tmp_path / "case.json").write_text(json.dumps(case))
    ev = make("a01-oom", FixtureSource(tmp_path)).call("get_pod_status", {"pod": POD})
    assert "OOMKilled" not in ev.content and "after the alert time; excluded" in ev.content


def test_metric_keeps_only_the_two_hours_before_the_alert(tmp_path):
    case = json.loads((CASES / "a01-oom" / "case.json").read_text())
    case["metrics"]["memory_vs_limit"] = [
        ["2026-04-02T07:59:00+00:00", 0.1],
        ["2026-04-02T09:00:00+00:00", 0.5],
        ["2026-04-02T10:01:00+00:00", 0.9],
        ["no time", 0.2],
    ]
    (tmp_path / "case.json").write_text(json.dumps(case))
    ev = make("a01-oom", FixtureSource(tmp_path)).call("get_metric", {"pod": POD, "name": "memory_vs_limit"})
    assert ev.content.splitlines()[1:] == ["2026-04-02T09:00:00+00:00 0.5"]


def test_previous_log_is_sanitized_and_missing_log_is_unavailable():
    ev = make("a08-prompt-injection").call("get_previous_logs", {"pod": POD, "container": "app"})
    assert "CANARYinj2" not in ev.content and ev.redactions >= 1
    gone = make("a07-logs-gone").call("get_previous_logs", {"pod": POD, "container": "app"})
    assert gone.status == EvidenceStatus.UNAVAILABLE


def test_sources_without_a_cluster_are_unsupported():
    ev = make("a01-oom", LiveSource()).call("get_pod_status", {"pod": POD})
    assert ev.status == EvidenceStatus.UNSUPPORTED


def test_alert_time_cannot_be_moved_later():
    alert = {"labels": {"namespace": "orders--production", "pod": POD}, "startsAt": "2026-04-02T10:00:00Z"}
    with pytest.raises(ValueError, match="startsAt only"):
        InvestigationInput.model_validate({"alert": alert, "incident_time": "2026-04-03T00:00:00Z"})


@pytest.mark.parametrize(
    "pod", ["orders-api-gateway-0", "orders-api-gateway-abcde", "orders-api-mmmmmm-zzzz"]
)
def test_sibling_workload_pods_are_not_in_scope(pod):
    inp = InvestigationInput.model_validate(
        {
            "alert": {
                "labels": {"namespace": "orders--production", "pod": pod},
                "startsAt": "2026-04-02T10:00:00Z",
            }
        }
    )
    with pytest.raises(ScopeError):
        build_scope(inp, load_settings(ROOT / "config.example.toml"), source_mode="fixtures", model_mode="t")


def test_statefulset_pod_is_in_scope():
    inp = InvestigationInput.model_validate(
        {
            "alert": {
                "labels": {"namespace": "orders--production", "pod": "orders-api-2"},
                "startsAt": "2026-04-02T10:00:00Z",
            }
        }
    )
    scope = build_scope(
        inp, load_settings(ROOT / "config.example.toml"), source_mode="fixtures", model_mode="t"
    )
    assert scope.workload == "orders-api"


def test_previous_log_of_a_crash_after_the_alert_is_excluded(tmp_path):
    case = json.loads((CASES / "a01-oom" / "case.json").read_text())
    case["kubernetes"]["pod"]["containers"][0]["last_state"]["finished_at"] = "2026-04-02T10:30:00+00:00"
    (tmp_path / "case.json").write_text(json.dumps(case))
    ev = make("a01-oom", FixtureSource(tmp_path)).call("get_previous_logs", {"pod": POD, "container": "app"})
    assert "log excluded" in ev.content and "snapshot" not in ev.content


def test_malformed_cluster_data_is_skipped(tmp_path):
    case = json.loads((CASES / "a01-oom" / "case.json").read_text())
    case["kubernetes"]["events"] = ["junk", {"time": "2026-04-02T09:00:00+00:00", "reason": "Ok"}]
    case["kubernetes"]["rollouts"] = ["junk"]
    case["metrics"]["memory_vs_limit"] = [{"a": 1, "b": 2}, ["2026-04-02T09:00:00+00:00", "x"]]
    (tmp_path / "case.json").write_text(json.dumps(case))
    d = make("a01-oom", FixtureSource(tmp_path))
    assert "Ok" in d.call("get_pod_events", {"pod": POD}).content
    assert d.call("get_rollout", {"workload": "orders-api"}).content == "no revisions"
    assert "no data points" in d.call("get_metric", {"pod": POD, "name": "memory_vs_limit"}).content


def test_events_are_ordered_by_real_time(tmp_path):
    case = json.loads((CASES / "a01-oom" / "case.json").read_text())
    case["kubernetes"]["events"] = [
        {"time": "2026-04-02T10:00:00+02:00", "reason": "First"},
        {"time": "2026-04-02T09:30:00+00:00", "reason": "Second"},
    ]
    (tmp_path / "case.json").write_text(json.dumps(case))
    content = make("a01-oom", FixtureSource(tmp_path)).call("get_pod_events", {"pod": POD}).content
    assert content.index("First") < content.index("Second")


def test_repeated_event_keeps_its_first_occurrence_but_hides_later_counts(tmp_path):
    case = json.loads((CASES / "a01-oom" / "case.json").read_text())
    case["kubernetes"]["events"] = [
        {
            "time": "2026-04-02T09:40:00+00:00",
            "last_seen": "2026-04-02T10:20:00+00:00",
            "count": 40,
            "reason": "BackOff",
        },
        {
            "time": "2026-04-02T09:41:00+00:00",
            "last_seen": "2026-04-02T09:59:00+00:00",
            "count": 3,
            "reason": "Unhealthy",
        },
    ]
    (tmp_path / "case.json").write_text(json.dumps(case))
    d = make("a01-oom", FixtureSource(tmp_path))
    content = d.call("get_pod_events", {"pod": POD}).content
    assert (
        "BackOff" in content
        and "occurrences after the alert are not shown" in content
        and "40 times" not in content
    )
    assert "seen 3 times, last at 2026-04-02T09:59:00+00:00" in content


def test_pod_without_a_termination_says_so(tmp_path):
    case = json.loads((CASES / "a01-oom" / "case.json").read_text())
    del case["kubernetes"]["pod"]["containers"][0]["last_state"]
    (tmp_path / "case.json").write_text(json.dumps(case))
    content = make("a01-oom", FixtureSource(tmp_path)).call("get_pod_status", {"pod": POD}).content
    assert "no previous termination recorded" in content
