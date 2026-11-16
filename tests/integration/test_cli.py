import json
import stat
from pathlib import Path

import pytest

from sre_investigator.cli import main

ROOT = Path(__file__).parents[2]

SCRIPT = {
    "decisions": [
        {
            "kind": "check",
            "tool": "get_runbook",
            "args": {"service": "orders-etl", "symptom": "missing column"},
        }
    ],
    "synthesis": [
        {
            "summary": "The load job failed because column discount_code is missing.",
            "conclusion": "suspected_cause",
            "observations": [
                {"statement": "load_orders failed with a missing column error.", "evidence_ids": ["#2"]}
            ],
            "hypotheses": [
                {"statement": "An upstream schema change dropped the column.", "supporting": ["#2"]}
            ],
            "missing_evidence": ["recent changes"],
            "next_step": "Run get_changes for the pipeline range; per runbook a human may run `dbt run`.",
        }
    ],
}


@pytest.fixture
def config(tmp_path):
    cfg = (ROOT / "config.example.toml").read_text()
    cfg = cfg.replace('db_path = "var/investigations.sqlite3"', f'db_path = "{tmp_path}/var/db.sqlite3"')
    cfg = cfg.replace('trace_path = "var/trace.jsonl"', f'trace_path = "{tmp_path}/var/trace.jsonl"')
    cfg = cfg.replace('runbook_root = "runbooks"', f'runbook_root = "{ROOT}/runbooks"')
    path = tmp_path / "config.toml"
    path.write_text(cfg)
    return path


@pytest.fixture
def case(case_dir, tmp_path):
    data = json.loads((case_dir / "case.json").read_text())
    data["input"] = {"project_id": 101, "pipeline_id": 5001, "incident_time": "2026-03-10T08:10:00+00:00"}
    (case_dir / "case.json").write_text(json.dumps(data))
    script = tmp_path / "script.json"
    script.write_text(json.dumps(SCRIPT))
    return case_dir, script


def test_investigate_case_end_to_end(config, case, tmp_path, capsys):
    case_dir, script = case
    out = tmp_path / "reports"
    code = main(
        [
            "--config",
            str(config),
            "investigate",
            "--case",
            str(case_dir),
            "--script",
            str(script),
            "--out",
            str(out),
        ]
    )
    assert code == 0
    md = capsys.readouterr().out
    assert "source=fixtures, model=scripted-fake" in md
    assert "suspected_cause" in md
    assert "not executed" in md
    assert "cost: unknown" in md
    files = sorted(p.name for p in out.iterdir())
    assert [f.rsplit(".", 1)[1] for f in files] == ["json", "md"]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in out.iterdir())
    report = json.loads(next(out.glob("*.json")).read_text())
    assert report["run_status"] == "completed"


def test_live_mode_is_blocked_with_exit_code_2(config, capsys):
    code = main(
        [
            "--config",
            str(config),
            "investigate",
            "--project",
            "101",
            "--pipeline",
            "5001",
            "--incident-time",
            "2026-03-10T08:10:00+00:00",
        ]
    )
    assert code == 2
    assert "blocked" in capsys.readouterr().out


def test_runs_and_purge(config, case, capsys):
    case_dir, script = case
    main(["--config", str(config), "investigate", "--case", str(case_dir), "--script", str(script)])
    capsys.readouterr()
    assert main(["--config", str(config), "runs"]) == 0
    assert "completed" in capsys.readouterr().out
    assert main(["--config", str(config), "purge", "--older-than-days", "0"]) == 0
    assert "purged 1 run(s)" in capsys.readouterr().out


def test_missing_script_is_a_clear_error(config, case, capsys):
    case_dir, _ = case
    code = main(["--config", str(config), "investigate", "--case", str(case_dir)])
    assert code == 64
    assert "script" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["investigate"],
        ["investigate", "--case", "x", "--project", "1"],
        ["purge", "--older-than-days", "abc"],
    ],
)
def test_argparse_errors_use_the_usage_exit_code(config, argv):
    with pytest.raises(SystemExit) as e:
        main(["--config", str(config), *argv])
    assert e.value.code == 64


def test_negative_purge_age_is_rejected(config, case, capsys):
    case_dir, script = case
    main(["--config", str(config), "investigate", "--case", str(case_dir), "--script", str(script)])
    assert main(["--config", str(config), "purge", "--older-than-days", "-5"]) == 64
    capsys.readouterr()
    main(["--config", str(config), "runs"])
    assert "completed" in capsys.readouterr().out


def test_unwritable_out_is_a_clean_error(config, case, tmp_path, capsys):
    case_dir, script = case
    blocker = tmp_path / "file"
    blocker.write_text("x")
    code = main(
        [
            "--config",
            str(config),
            "investigate",
            "--case",
            str(case_dir),
            "--script",
            str(script),
            "--out",
            str(blocker / "sub"),
        ]
    )
    assert code == 64
    assert "error:" in capsys.readouterr().err


def test_sigterm_is_turned_into_cancellation(config):
    import signal

    from sre_investigator import cli

    previous = signal.getsignal(signal.SIGTERM)
    try:
        cli.install_signal_handlers()
        with pytest.raises(KeyboardInterrupt):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_openrouter_without_key_is_a_usage_error(config, case, monkeypatch, capsys):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    case_dir, _ = case
    code = main(["--config", str(config), "investigate", "--model", "openrouter", "--case", str(case_dir)])
    assert code == 64
    assert "OPENROUTER_API_KEY" in capsys.readouterr().err


def test_judge_needs_a_real_model(config, capsys):
    assert main(["--config", str(config), "eval", "--root", str(ROOT / "evals"), "--judge"]) == 64
    assert "--judge" in capsys.readouterr().err


def test_eval_writes_json_and_review_sheet(config, tmp_path, capsys):
    out = tmp_path / "eval.json"
    assert (
        main(
            ["--config", str(config), "eval", "--root", str(ROOT / "evals"), "--baseline", "--out", str(out)]
        )
        == 0
    )
    assert json.loads(out.read_text())["cases"]
    assert "Human verdict" in out.with_suffix(".review.md").read_text()


def test_live_data_to_a_real_model_needs_explicit_opt_in(config, capsys, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    code = main(
        [
            "--config",
            str(config),
            "investigate",
            "--model",
            "openrouter",
            "--project",
            "101",
            "--pipeline",
            "5001",
            "--incident-time",
            "2026-03-10T08:10:00+00:00",
        ]
    )
    assert code == 64
    assert "--allow-real-data" in capsys.readouterr().err


def test_gitlab_live_source_needs_a_token(config, capsys, monkeypatch):
    monkeypatch.delenv("GITLAB_TOKEN", raising=False)
    config.write_text(config.read_text() + '\n[gitlab]\nbase_url = "https://gitlab.example.invalid"\n')
    code = main(
        [
            "--config",
            str(config),
            "investigate",
            "--project",
            "101",
            "--pipeline",
            "5001",
            "--incident-time",
            "2026-03-10T08:10:00+00:00",
        ]
    )
    assert code == 64
    assert "GITLAB_TOKEN" in capsys.readouterr().err


def test_gitlab_base_url_must_be_https(tmp_path):
    from sre_investigator.config import load_settings

    cfg = (
        ROOT / "config.example.toml"
    ).read_text() + '\n[gitlab]\nbase_url = "http://gitlab.example.invalid"\n'
    (tmp_path / "c.toml").write_text(cfg)
    with pytest.raises(ValueError, match="https"):
        load_settings(tmp_path / "c.toml")


def test_tokens_are_removed_from_the_environment_after_reading(config, monkeypatch):
    import os

    from sre_investigator import cli

    monkeypatch.setenv("GITLAB_TOKEN", "test-token-not-real")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    assert cli._take_secret("GITLAB_TOKEN") == "test-token-not-real"
    assert cli._take_secret("OPENROUTER_API_KEY") == "test-key-not-real"
    assert "GITLAB_TOKEN" not in os.environ and "OPENROUTER_API_KEY" not in os.environ
