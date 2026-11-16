"""Domain tools. Every call goes through Dispatcher: allowlist, scope, budget, timeout, sanitization."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sre_investigator.config import BudgetLimits
from sre_investigator.models import Evidence, EvidenceStatus, FailedCheck, InvestigationScope
from sre_investigator.policy import Budget, ToolDenied, run_with_timeout
from sre_investigator.sanitization import POLICY_VERSION, Sanitizer, safe_reference_url
from sre_investigator.sources import RunbookStore, Source, SourceUnavailable, SourceUnsupported

SHA = r"^[0-9a-f]{7,40}$"
PLAIN_TEXT = r"^[\w .-]{1,100}$"
SERVICE = r"^[a-z0-9][a-z0-9-]{0,62}$"
LOG_KEYWORDS = re.compile(
    r"error|exception|fatal|failed|failure|traceback|denied|forbidden|timeout|timed out|killed|"
    r"no space|oom|refused|does not exist|not found",
    re.IGNORECASE,
)
LOG_CONTEXT_LINES = 2
LOG_TAIL_LINES = 15
MAX_INCIDENTS = 5


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GetPipelineContext(Args):
    project_id: int
    pipeline_id: int


class GetJobLogExcerpt(Args):
    project_id: int
    job_id: int


class GetChanges(Args):
    project_id: int
    before: str = Field(pattern=SHA)
    after: str = Field(pattern=SHA)


class SearchPastIncidents(Args):
    service: str = Field(pattern=SERVICE)
    query: str = Field(pattern=PLAIN_TEXT)


class GetRunbook(Args):
    service: str = Field(pattern=SERVICE)
    symptom: str = Field(pattern=PLAIN_TEXT)


TOOL_ARGS: dict[str, type[Args]] = {
    "get_pipeline_context": GetPipelineContext,
    "get_job_log_excerpt": GetJobLogExcerpt,
    "get_changes": GetChanges,
    "search_past_incidents": SearchPastIncidents,
    "get_runbook": GetRunbook,
}

TOOL_DESCRIPTIONS = {
    "get_pipeline_context": "status, ref, commits and failed jobs of the investigated pipeline",
    "get_job_log_excerpt": "error lines with context plus the tail of one job's log",
    "get_changes": "commits between two SHAs up to the incident time",
    "search_past_incidents": "past incidents of an in-scope service, as leads only",
    "get_runbook": "the best matching approved runbook for a service and symptom",
}


@dataclass
class Fetched:
    text: str
    source_ref: str
    ref_url: str | None = None
    source_time: datetime | None = None
    complete: bool = True
    redactions: int = 0
    withheld: str | None = None


def _time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def log_excerpt(log: str) -> tuple[str, bool]:
    lines = log.splitlines()
    keep: set[int] = set(range(max(0, len(lines) - LOG_TAIL_LINES), len(lines)))
    for i, line in enumerate(lines):
        if LOG_KEYWORDS.search(line):
            keep.update(range(max(0, i - LOG_CONTEXT_LINES), min(len(lines), i + LOG_CONTEXT_LINES + 1)))
    out: list[str] = []
    prev = -1
    for i in sorted(keep):
        if i != prev + 1:
            out.append(f"[... {i - prev - 1} lines skipped ...]")
        out.append(lines[i])
        prev = i
    return "\n".join(out), len(keep) < len(lines)


class Dispatcher:
    def __init__(
        self,
        *,
        scope: InvestigationScope,
        source: Source,
        runbooks: RunbookStore,
        sanitizer: Sanitizer,
        budget: Budget,
        limits: BudgetLimits,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        on_call: Callable[[str, str, float], None] | None = None,
    ) -> None:
        self.scope = scope
        self._source = source
        self._runbooks = runbooks
        self._sanitizer = sanitizer
        self._budget = budget
        self._limits = limits
        self._now = now
        self._on_call = on_call
        self._seen: set[str] = set()
        self.evidence: dict[str, Evidence] = {}
        self.failed_checks: list[FailedCheck] = []

    def _deny(self, tool: str, reason: str) -> ToolDenied:
        self.failed_checks.append(FailedCheck(tool=tool, reason=f"denied: {reason}"))
        if self._on_call:
            self._on_call(tool, "denied", 0.0)
        return ToolDenied(reason)

    def _validate(self, tool: str, args: dict[str, Any]) -> Args:
        if tool not in TOOL_ARGS or tool not in self.scope.allowed_tools:
            raise self._deny(tool, "tool is not allowed")
        try:
            parsed = TOOL_ARGS[tool].model_validate(args)
        except ValidationError as exc:
            fields = ", ".join(".".join(map(str, e["loc"])) or "args" for e in exc.errors())
            raise self._deny(tool, f"invalid arguments ({fields})") from None
        values = parsed.model_dump()
        if "project_id" in values and values["project_id"] != self.scope.project_id:
            raise self._deny(tool, "project is outside the investigation scope")
        if "pipeline_id" in values and values["pipeline_id"] != self.scope.pipeline_id:
            raise self._deny(tool, "pipeline is outside the investigation scope")
        if "service" in values and values["service"] not in self.scope.services:
            raise self._deny(tool, "service is outside the investigation scope")
        return parsed

    def call(self, tool: str, args: dict[str, Any]) -> Evidence:
        parsed = self._validate(tool, args)
        key = f"{tool}:{json.dumps(parsed.model_dump(), sort_keys=True)}"
        if key in self._seen:
            raise self._deny(tool, "repeat of an identical check")
        self._budget.reserve_tool()
        self._seen.add(key)
        started = self._budget.elapsed_s()
        status = EvidenceStatus.OK
        detail: str | None = None
        fetched: Fetched | None = None
        try:
            fetched = run_with_timeout(
                lambda: self._fetch(parsed), self._budget.timeout_for(self._limits.source_timeout_s)
            )
        except ToolDenied as exc:
            raise self._deny(tool, str(exc)) from None
        except SourceUnsupported as exc:
            status, detail = EvidenceStatus.UNSUPPORTED, str(exc)
        except SourceUnavailable as exc:
            status, detail = EvidenceStatus.UNAVAILABLE, str(exc)
        except TimeoutError as exc:
            status, detail = EvidenceStatus.TIMEOUT, str(exc)
        except Exception as exc:
            status, detail = EvidenceStatus.UNAVAILABLE, f"source error ({type(exc).__name__})"
        if self._on_call:
            self._on_call(tool, status.value, self._budget.elapsed_s() - started)
        return self._record(tool, parsed, status, detail, fetched)

    def _record(
        self, tool: str, parsed: Args, status: EvidenceStatus, detail: str | None, fetched: Fetched | None
    ) -> Evidence:
        content: str | None = None
        truncated = False
        redactions = 0
        if fetched is not None:
            cleaned = self._sanitizer.clean(fetched.text)
            redactions = fetched.redactions + cleaned.redactions
            if fetched.withheld or cleaned.text is None:
                status, detail = EvidenceStatus.WITHHELD, fetched.withheld or cleaned.withheld_reason
            else:
                content = cleaned.text
                truncated = not fetched.complete
                if len(content) > self._limits.max_evidence_chars:
                    content = content[: self._limits.max_evidence_chars - 15] + "\n[... cut ...]"
                    truncated = True
        if detail is not None:
            detail = self._sanitizer.clean(detail).text or "detail withheld"
        if status is not EvidenceStatus.OK:
            self.failed_checks.append(FailedCheck(tool=tool, reason=f"{status.value}: {detail}"))
        evidence = Evidence(
            evidence_id=f"ev-{self.scope.investigation_id[:8]}-{len(self.evidence) + 1:02d}",
            investigation_id=self.scope.investigation_id,
            tool=tool,
            source_ref=fetched.source_ref if fetched else f"{tool}:{parsed.model_dump_json()}",
            ref_url=fetched.ref_url if fetched else None,
            source_time=fetched.source_time if fetched else None,
            observed_at=self._now(),
            status=status,
            content=content,
            detail=detail,
            truncated=truncated,
            redactions=redactions,
            policy_version=POLICY_VERSION,
        )
        self.evidence[evidence.evidence_id] = evidence
        return evidence

    def _in_time(self, value: Any) -> bool:
        t = _time(value)
        return t is not None and t <= self.scope.time_until

    def _fetch(self, args: Args) -> Fetched:
        src = self._source
        match args:
            case GetPipelineContext(project_id=p, pipeline_id=pl):
                data = src.pipeline(p, pl)
                failed = [j for j in data.get("jobs", []) if j.get("status") == "failed"]
                shown = failed[: self._limits.max_failed_jobs]
                body = {
                    k: data.get(k) for k in ("id", "status", "ref", "sha", "before_sha", "created_at")
                } | {
                    "failed_jobs": [
                        {k: j.get(k) for k in ("id", "name", "stage", "failure_reason", "finished_at")}
                        for j in shown
                    ],
                    "failed_jobs_total": len(failed),
                }
                return Fetched(
                    json.dumps(body, indent=1),
                    f"project/{p}/pipelines/{pl}",
                    safe_reference_url(data["web_url"]) if data.get("web_url") else None,
                    _time(data.get("created_at")),
                    complete=len(shown) == len(failed),
                )
            case GetJobLogExcerpt(project_id=p, job_id=j):
                job = src.job(p, j)
                if job.get("pipeline_id") != self.scope.pipeline_id or job.get("project_id") != p:
                    raise ToolDenied("job does not belong to the investigated pipeline")
                cleaned = self._sanitizer.clean(src.job_log(p, j))
                ref = f"project/{p}/jobs/{j}"
                if cleaned.text is None:
                    return Fetched("", ref, withheld=cleaned.withheld_reason)
                text, cut = log_excerpt(cleaned.text)
                return Fetched(
                    text, ref, None, _time(job.get("finished_at")), not cut, redactions=cleaned.redactions
                )
            case GetChanges(project_id=p, before=b, after=a):
                changes = src.changes(p, b, a)
                kept = [c for c in changes if self._in_time(c.get("committed_at"))]
                lines = [f"{c.get('sha')} {c.get('committed_at')} {c.get('title')}" for c in kept]
                if len(kept) < len(changes):
                    lines.append(f"[{len(changes) - len(kept)} change(s) after incident time excluded]")
                return Fetched("\n".join(lines) or "no changes in range", f"project/{p}/compare/{b}...{a}")
            case SearchPastIncidents(service=s, query=q):
                words = {w for w in q.lower().split() if len(w) > 2}
                hits = []
                for inc in src.incidents(s):
                    if not self._in_time(inc.get("created_at")):
                        continue
                    if words and not words & set(str(inc.get("summary", "")).lower().split()):
                        continue
                    item = {k: inc.get(k) for k in ("key", "created_at", "summary")}
                    if self._in_time(inc.get("resolved_at")):
                        item["resolution"] = inc.get("resolution")
                    hits.append(item)
                text = json.dumps(hits[:MAX_INCIDENTS], indent=1) if hits else "no matching past incidents"
                return Fetched(
                    "Past incidents are leads to verify, not proof of the same cause.\n" + text,
                    f"incidents/{s}?q={q}",
                    complete=len(hits) <= MAX_INCIDENTS,
                )
            case GetRunbook(service=s, symptom=sym):
                hit = self._runbooks.find(s, sym)
                if hit is None:
                    return Fetched("no matching runbook", f"runbooks/{s}")
                if not hit.updated or not self._in_time(f"{hit.updated}T00:00:00+00:00"):
                    return Fetched(
                        f"runbook {hit.name} has no update date or was updated after the incident time; "
                        "excluded",
                        f"runbooks/{hit.name}",
                    )
                header = f"runbook {hit.name} version {hit.version} updated {hit.updated}"
                return Fetched(f"{header}\n{hit.text}", f"runbooks/{hit.name}@{hit.version}")
        raise ToolDenied("unknown tool arguments")
