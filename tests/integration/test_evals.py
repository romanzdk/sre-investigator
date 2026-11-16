import json
import shutil
from pathlib import Path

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
