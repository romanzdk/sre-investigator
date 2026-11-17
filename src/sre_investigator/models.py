import re
import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, model_validator

from sre_investigator.config import ALERT_TOOLS, K8S_NAME, PIPELINE_TOOLS, SHARED_TOOLS, Settings

# Deployment pods are <workload>-<replicaset hash>-<5 chars>, StatefulSet pods <workload>-<ordinal>. The hash
# alphabet (Kubernetes SafeEncodeString) has no vowels, so "orders-api-gateway-0" is not an orders-api pod.
# ponytail: name-based; a live source should confirm the owner via ownerReferences.
_SAFE = "[bcdfghjklmnpqrstvwxz2456789]"
POD_SUFFIX = rf"(?:{_SAFE}{{6,10}}-{_SAFE}{{5}}|\d+)"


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


class AlertInput(BaseModel):
    """An Alertmanager alert. Only labels and startsAt are used; annotation text never sets scope."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    labels: dict[str, str]
    annotations: dict[str, str] = {}
    startsAt: AwareDatetime


class InvestigationInput(Strict):
    investigation_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    project_id: PositiveInt | None = None
    pipeline_id: PositiveInt | None = None
    alert: AlertInput | None = None
    incident_time: AwareDatetime
    service: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")

    @model_validator(mode="before")
    @classmethod
    def _alert_time(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("alert"), dict):
            if "incident_time" in data:
                raise ValueError("an alert investigation takes its time from startsAt only")
            return data | {"incident_time": data["alert"].get("startsAt")}
        return data

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        pipeline = self.project_id is not None and self.pipeline_id is not None
        if self.alert is not None and (self.project_id is not None or self.pipeline_id is not None):
            raise ValueError("give either a pipeline or an alert, not both")
        if self.alert is None and not pipeline:
            raise ValueError("a pipeline investigation needs project_id and pipeline_id")
        return self


class InvestigationScope(Strict):
    model_config = ConfigDict(extra="forbid", frozen=True)

    investigation_id: str
    project_id: int
    pipeline_id: int
    services: tuple[str, ...]
    namespace: str | None = None
    pod: str | None = None
    workload: str | None = None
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
    if inp.alert is not None:
        return _alert_scope(inp, inp.alert, settings, source_mode=source_mode, model_mode=model_mode)
    assert inp.project_id is not None and inp.pipeline_id is not None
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
        allowed_tools=frozenset(settings.allowed_tools) & frozenset(PIPELINE_TOOLS + SHARED_TOOLS),
        time_until=inp.incident_time,
        source_mode=source_mode,
        model_mode=model_mode,
    )


def _alert_scope(
    inp: InvestigationInput,
    alert: AlertInput,
    settings: Settings,
    *,
    source_mode: Literal["fixtures", "live"],
    model_mode: str,
) -> InvestigationScope:
    namespace, pod = alert.labels.get("namespace", ""), alert.labels.get("pod", "")
    if not (re.fullmatch(K8S_NAME, namespace) and len(namespace) <= 63 and re.fullmatch(K8S_NAME, pod)):
        raise ScopeError("alert has no valid namespace and pod labels")
    matches = [
        (workload, project)
        for project in settings.projects.values()
        if project.namespace == namespace
        for workload in project.workloads
        if re.fullmatch(rf"{re.escape(workload)}-{POD_SUFFIX}", pod)
    ]
    if not matches:
        raise ScopeError(f"pod {pod!r} in namespace {namespace!r} is not in the configured scope")
    workload, project = max(matches, key=lambda m: len(m[0]))
    if inp.service is not None and inp.service not in project.services:
        raise ScopeError(f"service {inp.service!r} is not configured for namespace {namespace!r}")
    return InvestigationScope(
        investigation_id=inp.investigation_id,
        project_id=project.project_id,
        pipeline_id=0,
        services=project.services,
        namespace=namespace,
        pod=pod,
        workload=workload,
        allowed_tools=frozenset(settings.allowed_tools) & frozenset(ALERT_TOOLS + SHARED_TOOLS),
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
