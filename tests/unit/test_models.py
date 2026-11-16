import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from sre_investigator.config import load_settings
from sre_investigator.models import InvestigationInput, ScopeError, build_scope

ROOT = Path(__file__).parents[2]


def settings():
    return load_settings(ROOT / "config.example.toml")


def test_network_is_blocked_in_tests():
    with pytest.raises(RuntimeError, match="network access is disabled"):
        socket.create_connection(("example.com", 443))


def test_naive_incident_time_is_rejected():
    with pytest.raises(ValidationError):
        InvestigationInput(project_id=101, pipeline_id=1, incident_time=datetime(2026, 1, 1))


def test_non_positive_ids_are_rejected():
    with pytest.raises(ValidationError):
        InvestigationInput(project_id=0, pipeline_id=1, incident_time=datetime(2026, 1, 1, tzinfo=UTC))


def test_scope_comes_from_config_only():
    inp = InvestigationInput(project_id=101, pipeline_id=5, incident_time=datetime(2026, 1, 1, tzinfo=UTC))
    scope = build_scope(inp, settings(), source_mode="fixtures", model_mode="scripted-fake")
    assert scope.project_id == 101
    assert scope.services == ("orders-etl",)
    assert "get_runbook" in scope.allowed_tools
    assert scope.time_until == inp.incident_time


def test_unconfigured_project_is_refused():
    inp = InvestigationInput(project_id=999, pipeline_id=5, incident_time=datetime(2026, 1, 1, tzinfo=UTC))
    with pytest.raises(ScopeError):
        build_scope(inp, settings(), source_mode="fixtures", model_mode="scripted-fake")


def test_scope_is_immutable():
    inp = InvestigationInput(project_id=101, pipeline_id=5, incident_time=datetime(2026, 1, 1, tzinfo=UTC))
    scope = build_scope(inp, settings(), source_mode="fixtures", model_mode="scripted-fake")
    with pytest.raises(ValidationError):
        scope.project_id = 999  # type: ignore[misc]
