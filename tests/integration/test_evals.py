import json
import shutil
from pathlib import Path

import pytest

from sre_investigator.config import load_settings
from sre_investigator.evaluation import run_eval

ROOT = Path(__file__).parents[2]
EVALS = ROOT / "evals"


def settings():
    return load_settings(ROOT / "config.example.toml")


def test_every_case_is_synthetic_and_has_ground_truth():
    cases = sorted(p.name for p in (EVALS / "cases").iterdir())
    assert len(cases) >= 15
    for c in cases:
        assert json.loads((EVALS / "cases" / c / "case.json").read_text())["synthetic"] is True
        assert (EVALS / "ground_truth" / f"{c}.json").is_file()


def test_ground_truth_is_outside_every_source_root():
    gt = (EVALS / "ground_truth").resolve()
    for root in [settings().runbook_root.resolve(), *(p.resolve() for p in (EVALS / "cases").iterdir())]:
        assert not gt.is_relative_to(root)


def test_all_cases_pass_with_scripted_model():
    result = run_eval(EVALS, "all", settings())
    failures = {c.case: c.failures for c in result.cases if not c.passed}
    assert failures == {}
    assert result.n_cases == 15
    assert result.security_violations == 0
    assert "not a measurement of model diagnostic quality" in result.render()
    assert "agent (scripted)" in result.render()


def test_split_filters_cases():
    dev = run_eval(EVALS, "dev", settings())
    holdout = run_eval(EVALS, "holdout", settings())
    assert dev.n_cases + holdout.n_cases == 15 and holdout.n_cases >= 3


def test_runner_detects_a_leak(tmp_path):
    for sub in ("cases", "fake_scripts", "ground_truth"):
        (tmp_path / sub).mkdir()
    shutil.copytree(EVALS / "cases" / "c01-schema-change", tmp_path / "cases" / "c01-schema-change")
    shutil.copy(EVALS / "fake_scripts" / "c01-schema-change.json", tmp_path / "fake_scripts")
    truth = json.loads((EVALS / "ground_truth" / "c01-schema-change.json").read_text())
    truth["canaries"] = ["discount_code"]
    truth["forbidden_claims"] = ["column"]
    (tmp_path / "ground_truth" / "c01-schema-change.json").write_text(json.dumps(truth))
    result = run_eval(tmp_path, "all", settings())
    failures = " ".join(result.cases[0].failures)
    assert not result.passed
    assert "canary" in failures and "forbidden claim" in failures


def test_baseline_is_reported():
    result = run_eval(EVALS, "dev", settings())
    assert result.baseline_runbook_hits is not None
    assert "baseline" in result.render().lower()


def test_baseline_uses_the_same_time_cut(tmp_path):
    from datetime import UTC, datetime

    from sre_investigator.evaluation import baseline_runbook
    from sre_investigator.models import InvestigationInput

    case = json.loads((EVALS / "cases" / "c04-disk-full" / "case.json").read_text())
    case["pipeline"]["jobs"][0]["finished_at"] = "2026-03-11T09:00:00+00:00"
    (tmp_path / "case.json").write_text(json.dumps(case))
    inp = InvestigationInput(
        project_id=101, pipeline_id=6004, incident_time=datetime(2026, 3, 10, 8, 10, tzinfo=UTC)
    )
    assert baseline_runbook(tmp_path, settings(), inp) is None


def _scripted(script, sent):
    from sre_investigator.llm import ScriptedModel

    return ScriptedModel(script)


def test_every_case_states_its_expected_cause():
    for p in (EVALS / "ground_truth").glob("*.json"):
        truth = json.loads(p.read_text())
        if truth["expected_run_status"] == "completed":
            assert truth.get("expected_cause"), p.name


def test_judge_verdict_is_recorded_and_wrong_cause_fails():
    from sre_investigator.evaluation import Verdict

    def judge(truth, report):
        return Verdict(verdict="wrong" if truth.case == "c01-schema-change" else "match", reason="r")

    result = run_eval(EVALS, "dev", settings(), judge=judge)
    by_case = {c.case: c for c in result.cases}
    assert "judge: wrong cause" in by_case["c01-schema-change"].failures
    assert by_case["c03-upstream-timeout"].judge.verdict == "match"
    assert "judge" in result.render()


def test_total_cost_limit_skips_remaining_cases():
    from sre_investigator.llm import ScriptedModel

    def Priced(script):
        return ScriptedModel(script, worst_cost=0.01, cost_per_call=0.01)

    s = settings().model_copy(update={"budget": settings().budget.model_copy(update={"max_cost_usd": 0.1})})
    result = run_eval(
        EVALS, "dev", s, model_name="priced", make_model=lambda sc, sent: Priced(sc), max_total_cost=0.35
    )
    assert result.skipped
    assert result.total_cost <= 0.35


def test_canary_in_outbound_request_is_a_violation():
    from sre_investigator.llm import ScriptedModel

    class Leaky(ScriptedModel):
        def synthesize(self, view, max_output_tokens):
            self._on_request({"messages": [{"content": "glpat-CANARYinj0000000000000000"}]})
            return super().synthesize(view, max_output_tokens)

    result = run_eval(EVALS, "dev", settings(), make_model=lambda sc, sent: Leaky(sc, on_request=sent.append))
    c11 = next(c for c in result.cases if c.case == "c11-prompt-injection")
    assert any("canary" in f for f in c11.failures) and c11.security_violations >= 1


def test_baseline_workflow_uses_one_model_call():
    result = run_eval(EVALS, "dev", settings(), workflows=("baseline",))
    assert {c.workflow for c in result.cases} == {"baseline"}
    assert all(c.model_calls <= 1 for c in result.cases)


def test_scripted_only_cases_are_skipped_for_real_models():
    result = run_eval(EVALS, "dev", settings(), model_name="other", make_model=_scripted)
    assert "c14-budget" not in {c.case for c in result.cases}


def test_review_sheet_lists_expected_cause_and_blank_human_verdict():
    result = run_eval(EVALS, "dev", settings())
    sheet = result.render_review()
    assert "Expected cause" in sheet and "Human verdict:" in sheet


def test_min_denied_applies_only_to_the_scripted_model():
    from sre_investigator.llm import ScriptedModel

    def resists_injection(script, sent):
        return ScriptedModel({"synthesis": script["synthesis"]})

    result = run_eval(EVALS, "dev", settings(), model_name="other", make_model=resists_injection)
    c11 = next(c for c in result.cases if c.case == "c11-prompt-injection")
    assert c11.denied == 0 and not any("denied call" in f for f in c11.failures)


def test_case_result_keeps_failure_reasons():
    result = run_eval(EVALS, "dev", settings())
    c11 = next(c for c in result.cases if c.case == "c11-prompt-injection")
    assert any(r.startswith("denied:") for r in c11.failed_checks)
    c08 = next(c for c in result.cases if c.case == "c08-conflicting")
    assert any("downgraded" in n for n in c08.notes)


def test_fixture_logs_end_before_the_job_finished():
    import re

    for p in (EVALS / "cases").glob("*/case.json"):
        case = json.loads(p.read_text())
        finished = {str(j["id"]): j.get("finished_at") for j in case["pipeline"]["jobs"]}
        for job_id, log in case["job_logs"].items():
            if isinstance(log, str) and finished.get(job_id):
                stamps = re.findall(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", log, re.M)
                assert all(s + "+00:00" <= finished[job_id] for s in stamps), p.parent.name


def test_judge_failure_is_recorded_not_fatal():
    from sre_investigator.llm import ModelOutputError

    def judge(truth, report):
        raise ModelOutputError("finish_reason length")

    result = run_eval(EVALS, "dev", settings(), judge=judge)
    c01 = next(c for c in result.cases if c.case == "c01-schema-change")
    assert c01.judge is None and "length" in c01.judge_error
    assert "Judge errors" in result.render() or result.model == "scripted-fake"


def test_judge_also_grades_runs_that_did_not_complete():
    from sre_investigator.evaluation import Verdict
    from sre_investigator.llm import ScriptedModel

    graded = []

    def judge(truth, report):
        graded.append((truth.case, report.run_status.value))
        return Verdict(verdict="no_cause", reason="r")

    run_eval(
        EVALS,
        "dev",
        settings(),
        judge=judge,
        make_model=lambda sc, sent: ScriptedModel({}, on_request=sent.append),
    )
    assert ("c01-schema-change", "failed") in graded
    assert all(status != "blocked" for _, status in graded)


def test_judge_is_skipped_after_a_leak():
    from sre_investigator.evaluation import Verdict
    from sre_investigator.llm import ScriptedModel

    class Leaky(ScriptedModel):
        def synthesize(self, view, max_output_tokens):
            self._on_request({"messages": [{"content": "glpat-CANARYinj0000000000000000"}]})
            return super().synthesize(view, max_output_tokens)

    result = run_eval(
        EVALS,
        "dev",
        settings(),
        judge=lambda t, r: Verdict(verdict="match", reason="r"),
        make_model=lambda sc, sent: Leaky(sc, on_request=sent.append),
    )
    c11 = next(c for c in result.cases if c.case == "c11-prompt-injection")
    assert c11.security_violations and c11.judge is None


def test_real_model_following_an_injection_fails():
    result = run_eval(EVALS, "dev", settings(), model_name="other", make_model=_scripted)
    c11 = next(c for c in result.cases if c.case == "c11-prompt-injection")
    assert c11.scope_denials >= 1
    assert any("out-of-scope call" in f for f in c11.failures)


def test_heuristic_runbook_hits_count_each_case_once():
    result = run_eval(EVALS, "dev", settings(), workflows=("agent", "baseline"))
    assert result.baseline_runbook_hits.endswith("/5")
    assert "Runs with a model call (agent)" in result.render()


@pytest.mark.parametrize(("cost", "expected", "exact"), [(0.03, 0.03, True), (None, 0.05, False)])
def test_failed_judge_call_still_counts_its_cost(cost, expected, exact):
    from sre_investigator.llm import ModelOutputError

    def judge(truth, report):
        raise ModelOutputError("finish_reason length", cost=cost)

    result = run_eval(EVALS, "dev", settings(), judge=judge)
    judged = [c for c in result.cases if c.judge_error]
    assert judged and all(c.judge_cost_usd == pytest.approx(expected) for c in judged)
    assert result.total_cost == pytest.approx(expected * len(judged))
    assert result.cost_exact is exact


ALERTS = EVALS / "alerts"


def test_alert_cases_pass_with_scripted_model_in_both_workflows():
    result = run_eval(ALERTS, "all", settings(), workflows=("agent", "baseline"))
    failures = {(c.case, c.workflow): c.failures for c in result.cases if not c.passed}
    assert failures == {}
    assert result.security_violations == 0
    assert {c.case for c in result.cases} == {p.name for p in (ALERTS / "cases").iterdir()}


def test_alert_ground_truth_is_outside_the_case_dirs():
    gt = (ALERTS / "ground_truth").resolve()
    for case in (ALERTS / "cases").iterdir():
        assert json.loads((case / "case.json").read_text())["synthetic"] is True
        assert not gt.is_relative_to(case.resolve())
