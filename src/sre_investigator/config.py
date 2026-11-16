import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt

ALL_TOOLS = (
    "get_pipeline_context",
    "get_job_log_excerpt",
    "get_changes",
    "search_past_incidents",
    "get_runbook",
)


class InputError(ValueError):
    """Bad configuration or input file supplied by the user."""


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BudgetLimits(Frozen):
    max_tool_calls: PositiveInt = 10
    max_model_calls: PositiveInt = 8
    wall_clock_s: PositiveFloat = 300
    source_timeout_s: PositiveFloat = 10
    model_timeout_s: PositiveFloat = 120
    max_evidence_chars: PositiveInt = 4000
    max_context_chars: PositiveInt = 24000
    max_output_tokens: PositiveInt = 8000
    max_decide_tokens: PositiveInt = 4000
    max_failed_jobs: PositiveInt = 3
    max_cost_usd: PositiveFloat = 1.0


class GitLabConfig(Frozen):
    base_url: str = Field(pattern=r"^https://[^/@\s]+/?$")
    timeout_s: PositiveFloat = 20
    max_log_bytes: PositiveInt = 2_000_000


class ModelConfig(Frozen):
    name: str = "anthropic/claude-sonnet-5.5"
    reasoning_effort: str = "medium"
    price_in_per_mtok: PositiveFloat = 2.0
    price_out_per_mtok: PositiveFloat = 10.0


class ProjectConfig(Frozen):
    project_id: PositiveInt
    services: tuple[str, ...] = Field(min_length=1)


class Settings(Frozen):
    projects: dict[str, ProjectConfig]
    allowed_tools: tuple[str, ...] = ALL_TOOLS
    budget: BudgetLimits = BudgetLimits()
    model: ModelConfig = ModelConfig()
    gitlab: GitLabConfig | None = None
    db_path: Path
    trace_path: Path
    runbook_root: Path
    retention_days: PositiveInt = 14
    pseudonymize_patterns: dict[str, str] = {}
    forbidden_patterns: dict[str, str] = {}

    def project(self, project_id: int) -> ProjectConfig | None:
        return next((p for p in self.projects.values() if p.project_id == project_id), None)


def load_settings(path: Path) -> Settings:
    raw = tomllib.loads(path.read_text())
    base = path.resolve().parent
    for key in ("db_path", "trace_path", "runbook_root"):
        if key in raw:
            raw[key] = base / raw[key]
    unknown = set(raw.get("allowed_tools", ())) - set(ALL_TOOLS)
    if unknown:
        raise InputError(f"unknown tools in allowed_tools: {sorted(unknown)}")
    return Settings.model_validate(raw)
