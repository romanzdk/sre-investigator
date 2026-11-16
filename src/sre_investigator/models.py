import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, model_validator

from sre_investigator.config import Settings


class ScopeError(Exception):
    pass


class RunStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    FAILED = "failed"
    BUDGET_EXCEEDED = "budget_exceeded"
    CANCELLED = "cancelled"


class Conclusion(StrEnum):
    SUPPORTED_CAUSE = "supported_cause"
    SUSPECTED_CAUSE = "suspected_cause"
    INCONCLUSIVE = "inconclusive"
    NOT_EVALUATED = "not_evaluated"


class EvidenceStatus(StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED = "unsupported"
    TIMEOUT = "timeout"
    WITHHELD = "withheld"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvestigationInput(Strict):
    investigation_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    project_id: PositiveInt
    pipeline_id: PositiveInt
    incident_time: AwareDatetime
    service: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")


class InvestigationScope(Strict):
    model_config = ConfigDict(extra="forbid", frozen=True)

    investigation_id: str
    project_id: int
    pipeline_id: int
    services: tuple[str, ...]
    allowed_tools: frozenset[str]
    time_until: datetime
    source_mode: Literal["fixtures", "live"]
    model_mode: str


def build_scope(
    inp: InvestigationInput,
    settings: Settings,
    *,
    source_mode: Literal["fixtures", "live"],
    model_mode: str,
) -> InvestigationScope:
    project = settings.project(inp.project_id)
    if project is None:
        raise ScopeError(f"project {inp.project_id} is not in the configured scope")
    if inp.service is not None and inp.service not in project.services:
        raise ScopeError(f"service {inp.service!r} is not configured for project {inp.project_id}")
    return InvestigationScope(
        investigation_id=inp.investigation_id,
        project_id=inp.project_id,
        pipeline_id=inp.pipeline_id,
        services=project.services,
        allowed_tools=frozenset(settings.allowed_tools),
        time_until=inp.incident_time,
        source_mode=source_mode,
        model_mode=model_mode,
    )


class Evidence(Strict):
    evidence_id: str
    investigation_id: str
    tool: str
    source_ref: str
    ref_url: str | None = None
    source_time: datetime | None = None
    observed_at: datetime
    status: EvidenceStatus
    content: str | None = None
    detail: str | None = None
    truncated: bool = False
    redactions: int = 0
    policy_version: str


class Observation(Strict):
    statement: str = Field(min_length=1, max_length=500)
    evidence_ids: list[str] = Field(min_length=1)


class Hypothesis(Strict):
    statement: str = Field(min_length=1, max_length=500)
    supporting: list[str] = []
    contradicting: list[str] = []


class Decision(Strict):
    kind: Literal["check", "finish"]
    tool: str | None = Field(default=None, max_length=64)
    args: dict[str, Any] = {}
    observations: list[Observation] = []
    hypotheses: list[Hypothesis] = []
    missing: list[str] = []

    @model_validator(mode="after")
    def _tool_for_check(self) -> Self:
        if self.kind == "check" and not self.tool:
            raise ValueError("a check decision needs a tool")
        return self


class ReportDraft(Strict):
    summary: str = Field(min_length=1, max_length=1500)
    conclusion: Conclusion
    observations: list[Observation] = []
    hypotheses: list[Hypothesis] = []
    missing_evidence: list[str] = []
    next_step: str = Field(min_length=1, max_length=800)


class FailedCheck(Strict):
    tool: str
    reason: str


class Reference(Strict):
    evidence_id: str
    tool: str
    source_ref: str
    ref_url: str | None
    status: EvidenceStatus


class Metrics(Strict):
    tool_calls: int
    model_calls: int
    wall_ms: int
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    cost_exact: bool | None = None


class Report(Strict):
    investigation_id: str
    run_status: RunStatus
    conclusion: Conclusion
    mode: dict[str, str]
    summary: str
    observations: list[Observation] = []
    hypotheses: list[Hypothesis] = []
    missing_evidence: list[str] = []
    failed_checks: list[FailedCheck] = []
    next_step: str
    references: list[Reference] = []
    metrics: Metrics
    limitations: list[str] = []
    validation_notes: list[str] = []
    versions: dict[str, str] = {}


class ModelView(Strict):
    investigation_id: str
    phase: Literal["decide", "synthesize"]
    task: str
    scope: dict[str, Any]
    evidence: list[dict[str, Any]]
    failed_checks: list[FailedCheck]
    budget: dict[str, Any]
    prompt_version: str
    feedback: list[str] = []
