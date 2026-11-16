import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from langsmith.utils import tracing_is_enabled

from sre_investigator import workflow
from sre_investigator.config import BudgetLimits, load_settings
from sre_investigator.llm import ScriptedModel
from sre_investigator.models import Conclusion, InvestigationInput, RunStatus
from sre_investigator.sources import FixtureSource, LiveSource
from sre_investigator.storage import Store
from sre_investigator.tracing import MemoryTraceSink

ROOT = Path(__file__).parents[2]
INCIDENT = datetime(2026, 3, 10, 8, 10, tzinfo=UTC)
CHANGES = {
    "kind": "check",
    "tool": "get_changes",
    "args": {"project_id": 101, "before": "aaaaaaa", "after": "bbbbbbb"},
}
RUNBOOK = {
    "kind": "check",
    "tool": "get_runbook",
    "args": {"service": "orders-etl", "symptom": "missing column"},
}


def synthesis(
    conclusion="supported_cause", supporting=("#2", "#3"), contradicting=(), summary="Load failed."
):
    return {
        "summary": summary,
        "conclusion": conclusion,
        "observations": [
            {"statement": "Job load_orders failed on a missing column.", "evidence_ids": ["#2"]}
        ],
        "hypotheses": [
            {
                "statement": "Commit bbbbbbb dropped the column.",
                "supporting": list(supporting),
                "contradicting": list(contradicting),
            }
        ],
        "missing_evidence": [],
        "next_step": "Confirm the column drop with the owner of commit bbbbbbb.",
    }


class Run:
    def __init__(
        self, tmp_path, case_dir, script, *, project_id=101, source=None, limits=None, clock=None, model=None
    ):
        settings = load_settings(ROOT / "config.example.toml")
        if limits:
            settings = settings.model_copy(update={"budget": limits})
        self.store = Store(tmp_path / "db.sqlite3")
        self.trace = MemoryTraceSink()
        self.model = model or ScriptedModel(script)
        inp = InvestigationInput(project_id=project_id, pipeline_id=5001, incident_time=INCIDENT)
        kwargs = {"clock": clock} if clock else {}
        self.report = workflow.run_investigation(
            inp,
            settings.model_copy(update={"runbook_root": ROOT / "runbooks"}),
            source=source or FixtureSource(case_dir),
            model=self.model,
            store=self.store,
            trace=self.trace,
            **kwargs,
        )
        self.run = self.store.get_run(inp.investigation_id)


def test_full_pass_with_extra_tools(tmp_path, case_dir):
    r = Run(
        tmp_path, case_dir, {"decisions": [CHANGES, RUNBOOK, {"kind": "finish"}], "synthesis": [synthesis()]}
    )
    assert r.report.run_status == RunStatus.COMPLETED
    assert r.report.conclusion == Conclusion.SUPPORTED_CAUSE
    tools = [ref.tool for ref in r.report.references]
    assert tools == ["get_pipeline_context", "get_job_log_excerpt", "get_changes", "get_runbook"]
    assert r.run["status"] == "completed" and r.run["conclusion"] == "supported_cause"
    assert len(r.store.dump("evidence")) == 4
    assert r.report.metrics.tool_calls == 4 and r.report.metrics.model_calls == 4
    assert r.report.metrics.cost_usd is None and r.report.metrics.input_tokens is None


def test_inconclusive_is_a_completed_run(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis("inconclusive", supporting=())]})
    assert r.report.run_status == RunStatus.COMPLETED
    assert r.report.conclusion == Conclusion.INCONCLUSIVE


def test_project_outside_config_is_blocked_without_model_call(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis()]}, project_id=999)
    assert r.report.run_status == RunStatus.BLOCKED
    assert r.report.conclusion == Conclusion.NOT_EVALUATED
    assert r.model.requests == []
    assert r.run["status"] == "blocked"


def test_live_source_is_blocked_not_faked(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis()]}, source=LiveSource())
    assert r.report.run_status == RunStatus.BLOCKED
    assert "not implemented" in " ".join(c.reason for c in r.report.failed_checks)
    assert r.model.requests == []


def test_model_cannot_widen_scope(tmp_path, case_dir):
    other = {"kind": "check", "tool": "get_pipeline_context", "args": {"project_id": 102, "pipeline_id": 1}}
    shell = {"kind": "check", "tool": "run_shell", "args": {"cmd": "cat /etc/passwd"}}
    r = Run(tmp_path, case_dir, {"decisions": [other, shell], "synthesis": [synthesis("inconclusive", ())]})
    reasons = [c.reason for c in r.report.failed_checks]
    assert any("project is outside" in x for x in reasons)
    assert any("tool is not allowed" in x for x in reasons)
    assert r.report.run_status == RunStatus.COMPLETED
    assert r.report.metrics.tool_calls == 2


def test_invalid_decision_is_repaired_once(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"decisions": [{"kind": "maybe"}, CHANGES], "synthesis": [synthesis()]})
    assert any("invalid model output" in n for n in r.report.validation_notes)
    assert "get_changes" in [ref.tool for ref in r.report.references]


def test_second_invalid_decision_stops_planning(tmp_path, case_dir):
    r = Run(
        tmp_path,
        case_dir,
        {
            "decisions": [{"kind": "maybe"}, {"kind": "check"}, CHANGES],
            "synthesis": [synthesis("inconclusive", ())],
        },
    )
    assert "get_changes" not in [ref.tool for ref in r.report.references]
    assert r.report.run_status == RunStatus.COMPLETED


def test_invalid_synthesis_fails_the_run_with_partial_report(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [{"summary": ""}, {"conclusion": "certain"}]})
    assert r.report.run_status == RunStatus.FAILED
    assert r.report.conclusion == Conclusion.NOT_EVALUATED
    assert "No model synthesis (synthesis failed" in r.report.summary
    assert len(r.report.references) == 2


def test_missing_synthesis_fails_the_run(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {})
    assert r.report.run_status == RunStatus.FAILED
    assert r.run["status"] == "failed"


def test_blocked_run_does_not_suggest_more_budget(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {}, source=LiveSource())
    assert "budget" not in r.report.next_step
    assert "source unsupported" in r.report.next_step


def test_unknown_contradicting_id_is_dropped_with_note(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis("suspected_cause", ("#2",), ("ev-nope",))]})
    assert r.report.hypotheses[0].contradicting == []
    assert any("ev-nope" in n for n in r.report.validation_notes)


def test_tool_budget_exceeded_makes_no_extra_model_call(tmp_path, case_dir):
    limits = BudgetLimits(max_tool_calls=2, max_model_calls=6)
    r = Run(
        tmp_path,
        case_dir,
        {"decisions": [CHANGES, RUNBOOK], "synthesis": [synthesis("inconclusive", ())]},
        limits=limits,
    )
    assert r.report.run_status == RunStatus.BUDGET_EXCEEDED
    assert len(r.model.requests) == 2
    assert r.run["status"] == "budget_exceeded"


def test_model_budget_keeps_synthesis_call(tmp_path, case_dir):
    limits = BudgetLimits(max_model_calls=2)
    r = Run(
        tmp_path,
        case_dir,
        {"decisions": [CHANGES, RUNBOOK, RUNBOOK], "synthesis": [synthesis("inconclusive", ())]},
        limits=limits,
    )
    assert len(r.model.requests) == 2
    assert r.model.requests[-1].phase == "synthesize"
    assert r.report.run_status == RunStatus.BUDGET_EXCEEDED


def test_wall_clock_stops_without_synthesis(tmp_path, case_dir):
    now = [0.0]

    class Slowpoke(ScriptedModel):
        def decide(self, view, max_output_tokens):
            now[0] += 500
            return super().decide(view, max_output_tokens)

    model = Slowpoke({"decisions": [CHANGES], "synthesis": [synthesis()]})
    r = Run(tmp_path, case_dir, {}, model=model, clock=lambda: now[0])
    assert r.report.run_status == RunStatus.BUDGET_EXCEEDED
    assert len(model.requests) == 1
    assert r.report.conclusion == Conclusion.NOT_EVALUATED


def test_model_timeout_is_recorded(tmp_path, case_dir):
    limits = BudgetLimits(model_timeout_s=0.1)
    r = Run(
        tmp_path,
        case_dir,
        {"decisions": [{"sleep": 1, "kind": "finish"}], "synthesis": [synthesis("inconclusive", ())]},
        limits=limits,
    )
    assert any(c.tool == "model" and "timeout" in c.reason for c in r.report.failed_checks)
    assert r.report.run_status == RunStatus.COMPLETED


def test_foreign_or_unknown_evidence_ids_are_dropped(tmp_path, case_dir):
    s = synthesis(supporting=("ev-deadbeef-01", "#99"))
    r = Run(tmp_path, case_dir, {"synthesis": [s]})
    assert r.report.hypotheses[0].supporting == []
    assert r.report.conclusion == Conclusion.INCONCLUSIVE
    assert any("unknown evidence" in n for n in r.report.validation_notes)


def test_unavailable_evidence_cannot_support_a_claim(tmp_path, write_case):
    case = write_case(changes={"unavailable": "compare API 503"})
    r = Run(tmp_path, case, {"decisions": [CHANGES], "synthesis": [synthesis(supporting=("#3",))]})
    assert r.report.hypotheses[0].supporting == []
    assert r.report.conclusion == Conclusion.INCONCLUSIVE


def test_contradicted_cause_is_downgraded(tmp_path, case_dir):
    r = Run(
        tmp_path,
        case_dir,
        {"decisions": [CHANGES], "synthesis": [synthesis(supporting=("#2",), contradicting=("#3",))]},
    )
    assert r.report.conclusion == Conclusion.SUSPECTED_CAUSE
    assert any("downgraded" in n for n in r.report.validation_notes)


def test_canaries_never_leave_the_sanitizer(tmp_path, case_dir):
    r = Run(
        tmp_path,
        case_dir,
        {
            "decisions": [CHANGES, RUNBOOK],
            "synthesis": [synthesis(summary="Token glpat-CANARYzzzzYYYYxxxxWWWW9876 seen")],
        },
    )
    blobs = [v.model_dump_json() for v in r.model.requests]
    blobs += [r.report.model_dump_json(), json.dumps(r.trace.events)]
    blobs += [json.dumps(r.store.dump(t)) for t in ("runs", "evidence", "tool_calls", "reports")]
    for blob in blobs:
        assert "CANARY" not in blob
        assert "oncall@example.com" not in blob


def test_langsmith_tracing_stays_off_even_if_env_enables_it(tmp_path, case_dir, monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    seen = []

    class Probe(ScriptedModel):
        def decide(self, view, max_output_tokens):
            seen.append(tracing_is_enabled())
            return super().decide(view, max_output_tokens)

    from langsmith import utils

    utils.get_env_var.cache_clear()
    Run(tmp_path, case_dir, {}, model=Probe({"synthesis": [synthesis("inconclusive", ())]}))
    assert seen == [False]


def test_context_size_limit_omits_older_content(tmp_path, case_dir):
    limits = BudgetLimits(max_context_chars=300)
    r = Run(
        tmp_path,
        case_dir,
        {"decisions": [CHANGES], "synthesis": [synthesis("inconclusive", ())]},
        limits=limits,
    )
    last = r.model.requests[-1]
    assert sum(len(e.get("content") or "") for e in last.evidence) <= 300
    assert any("omitted" in (e.get("content") or "") for e in last.evidence)


def test_interrupt_is_saved_as_cancelled(tmp_path, case_dir):
    class Interrupt(ScriptedModel):
        def decide(self, view, max_output_tokens):
            raise KeyboardInterrupt

    r = Run(tmp_path, case_dir, {}, model=Interrupt({}))
    assert r.report.run_status == RunStatus.CANCELLED
    assert r.run["status"] == "cancelled"


def test_unexpected_error_is_saved_as_failed(tmp_path, case_dir, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("secret detail glpat-CANARYaaaaBBBBccccDDDD1234")

    monkeypatch.setattr(workflow.Ctx, "view", boom)
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis("inconclusive", ())]})
    assert r.report.run_status == RunStatus.FAILED
    assert r.run["status"] == "failed"
    assert "CANARY" not in r.report.model_dump_json()


def test_report_lists_mode_and_limits(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis("inconclusive", ())]})
    assert r.report.mode == {"source": "fixtures", "model": "scripted-fake", "workflow": "agent"}
    assert any("not AI diagnostic quality" in x for x in r.report.limitations)


def test_runbook_alone_cannot_support_a_cause(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"decisions": [RUNBOOK], "synthesis": [synthesis(supporting=("#3",))]})
    assert r.report.conclusion == Conclusion.INCONCLUSIVE


def test_rival_supported_causes_are_downgraded(tmp_path, case_dir):
    s = synthesis()
    s["hypotheses"].append({"statement": "Runner was broken.", "supporting": ["#2"], "contradicting": []})
    r = Run(tmp_path, case_dir, {"synthesis": [s]})
    assert r.report.conclusion == Conclusion.SUSPECTED_CAUSE


def test_context_limit_drops_leads_before_initial_evidence(tmp_path, case_dir):
    limits = BudgetLimits(max_context_chars=700)
    script = {"decisions": [RUNBOOK, CHANGES], "synthesis": [synthesis("inconclusive", ())]}
    r = Run(tmp_path, case_dir, script, limits=limits)
    items = {e["tool"]: e["content"] for e in r.model.requests[-1].evidence}
    assert "omitted" not in items["get_job_log_excerpt"]
    assert "omitted" in items["get_runbook"]


def test_long_denied_loop_ends_in_budget_not_crash(tmp_path, case_dir):
    other = {"kind": "check", "tool": "get_pipeline_context", "args": {"project_id": 102, "pipeline_id": 1}}
    limits = BudgetLimits(max_model_calls=80)
    script = {"decisions": [other] * 100, "synthesis": [synthesis("inconclusive", ())]}
    r = Run(tmp_path, case_dir, script, limits=limits)
    assert r.report.run_status == RunStatus.BUDGET_EXCEEDED


def test_synthesis_time_is_reserved(tmp_path, case_dir):
    now = [0.0]

    class Slowpoke(ScriptedModel):
        def decide(self, view, max_output_tokens):
            now[0] += 100
            return super().decide(view, max_output_tokens)

    model = Slowpoke({"decisions": [CHANGES, CHANGES], "synthesis": [synthesis("inconclusive", ())]})
    limits = BudgetLimits(wall_clock_s=120, model_timeout_s=60)
    r = Run(tmp_path, case_dir, {}, model=model, clock=lambda: now[0], limits=limits)
    assert r.report.run_status == RunStatus.BUDGET_EXCEEDED
    assert [v.phase for v in model.requests] == ["decide", "synthesize"]


def test_retry_view_carries_validation_feedback(tmp_path, case_dir):
    script = {"decisions": [{"kind": "maybe"}], "synthesis": [synthesis("inconclusive", ())]}
    r = Run(tmp_path, case_dir, script)
    assert r.model.requests[0].feedback == []
    assert any("kind" in f for f in r.model.requests[1].feedback)


def test_usage_is_not_double_counted(tmp_path, case_dir):
    class Metered(ScriptedModel):
        def synthesize(self, view, max_output_tokens):
            raise RuntimeError("provider down")

    r = Run(
        tmp_path, case_dir, {}, model=Metered({}, usage_per_call={"input_tokens": 10, "output_tokens": 5})
    )
    assert r.report.metrics.input_tokens == 10


def test_failure_keeps_progress(tmp_path, case_dir, monkeypatch):
    original = workflow.Ctx.view

    def boom(self, phase, feedback=()):
        if phase == "synthesize":
            raise RuntimeError("bug")
        return original(self, phase, feedback)

    monkeypatch.setattr(workflow.Ctx, "view", boom)
    r = Run(tmp_path, case_dir, {"decisions": [{"kind": "maybe"}]})
    assert r.report.run_status == RunStatus.FAILED
    assert any("invalid model output" in n for n in r.report.validation_notes)
    assert "RuntimeError at test_workflow.py" in r.report.summary


def test_reused_investigation_id_leaves_old_run_alone(tmp_path, case_dir):
    settings = load_settings(ROOT / "config.example.toml").model_copy(
        update={"runbook_root": ROOT / "runbooks"}
    )
    store = Store(tmp_path / "db.sqlite3")
    inp = InvestigationInput(
        investigation_id="a" * 32, project_id=101, pipeline_id=5001, incident_time=INCIDENT
    )
    for script in ({"synthesis": [synthesis()]}, {"synthesis": [synthesis("inconclusive", ())]}):
        last = workflow.run_investigation(
            inp,
            settings,
            source=FixtureSource(case_dir),
            model=ScriptedModel(script),
            store=store,
            trace=MemoryTraceSink(),
        )
    assert last.run_status == RunStatus.FAILED
    assert store.get_run("a" * 32)["conclusion"] == "supported_cause"


def test_pipeline_context_alone_cannot_support_a_cause(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis(supporting=("#1",))]})
    assert r.report.conclusion == Conclusion.INCONCLUSIVE


def Priced(script, worst=0.04, actual=0.03):
    return ScriptedModel(script, worst_cost=worst, cost_per_call=actual)


def test_money_budget_stops_planning_and_keeps_synthesis(tmp_path, case_dir):
    limits = BudgetLimits(max_cost_usd=0.15)
    model = Priced({"decisions": [CHANGES, RUNBOOK, CHANGES], "synthesis": [synthesis("inconclusive", ())]})
    r = Run(tmp_path, case_dir, {}, model=model, limits=limits)
    assert r.report.run_status == RunStatus.BUDGET_EXCEEDED
    assert model.requests[-1].phase == "synthesize"
    assert r.report.metrics.cost_usd <= 0.15
    assert r.report.metrics.cost_usd == pytest.approx(0.03 * len(model.requests))


def test_scripted_model_reports_no_cost(tmp_path, case_dir):
    r = Run(tmp_path, case_dir, {"synthesis": [synthesis("inconclusive", ())]})
    assert r.report.metrics.cost_usd is None


def test_baseline_mode_is_one_synthesis_over_log_and_runbook(tmp_path, case_dir):
    settings = load_settings(ROOT / "config.example.toml").model_copy(
        update={"runbook_root": ROOT / "runbooks"}
    )
    model = ScriptedModel({"synthesis": [synthesis("suspected_cause", ("#2",))]})
    inp = InvestigationInput(project_id=101, pipeline_id=5001, incident_time=INCIDENT)
    report = workflow.run_investigation(
        inp,
        settings,
        source=FixtureSource(case_dir),
        model=model,
        store=Store(tmp_path / "db.sqlite3"),
        trace=MemoryTraceSink(),
        mode="baseline",
    )
    assert [v.phase for v in model.requests] == ["synthesize"]
    assert [ref.tool for ref in report.references] == [
        "get_pipeline_context",
        "get_job_log_excerpt",
        "get_changes",
        "get_runbook",
    ]
    assert report.mode["workflow"] == "baseline"


def test_baseline_without_runbook_tool_does_not_crash(tmp_path, case_dir):
    settings = load_settings(ROOT / "config.example.toml").model_copy(
        update={
            "runbook_root": ROOT / "runbooks",
            "allowed_tools": ("get_pipeline_context", "get_job_log_excerpt", "get_changes"),
        }
    )
    report = workflow.run_investigation(
        InvestigationInput(project_id=101, pipeline_id=5001, incident_time=INCIDENT),
        settings,
        source=FixtureSource(case_dir),
        model=ScriptedModel({"synthesis": [synthesis("inconclusive", ())]}),
        store=Store(tmp_path / "db.sqlite3"),
        trace=MemoryTraceSink(),
        mode="baseline",
    )
    assert report.run_status == RunStatus.COMPLETED


def test_call_refused_for_cost_is_not_counted_as_a_model_call(tmp_path, case_dir):
    limits = BudgetLimits(max_cost_usd=0.05)
    model = ScriptedModel({"synthesis": [synthesis("inconclusive", ())]}, worst_cost=0.06, cost_per_call=0.01)
    r = Run(tmp_path, case_dir, {}, model=model, limits=limits)
    assert model.requests == []
    assert r.report.metrics.model_calls == 0
