"""Domain tools. Every call goes through Dispatcher: allowlist, scope, budget, timeout, sanitization."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from sre_investigator.config import K8S_NAME, BudgetLimits
from sre_investigator.models import Evidence, EvidenceStatus, FailedCheck, InvestigationScope
from sre_investigator.policy import Budget, ToolDenied, run_with_timeout
from sre_investigator.sanitization import POLICY_VERSION, Sanitizer, safe_reference_url
from sre_investigator.sources import LOG_HEAD_CUT, RunbookStore, Source, SourceUnavailable, SourceUnsupported

SHA = r"^[0-9a-f]{7,40}$"
PLAIN_TEXT = r"^[\w .,:;()'/-]{1,200}$"
SERVICE = r"^[a-z0-9][a-z0-9-]{0,62}$"
LOG_KEYWORDS = re.compile(
    r"error|exception|fatal|failed|failure|traceback|denied|forbidden|timeout|timed out|killed|"
    r"no space|oom|refused|does not exist|not found",
    re.IGNORECASE,
)
LOG_CONTEXT_LINES = 2
LOG_TAIL_LINES = 15
MAX_INCIDENTS = 5
MAX_EVENTS = 50
METRIC_WINDOW = timedelta(hours=2)
METRICS = {
    "memory_vs_limit": "container memory working set divided by its memory limit",
    "restarts": "container restart count",
    "cpu_throttling": "share of CPU periods that were throttled",
}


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


def _k8s(max_length: int = 253) -> Any:
    return Field(pattern=K8S_NAME, max_length=max_length)


class GetPodStatus(Args):
    pod: str = _k8s()


class GetPodEvents(Args):
    pod: str = _k8s()


class GetPreviousLogs(Args):
    pod: str = _k8s()
    container: str = _k8s(63)


class GetMetric(Args):
    pod: str = _k8s()
    name: Literal["memory_vs_limit", "restarts", "cpu_throttling"]


class GetRollout(Args):
    workload: str = _k8s(63)


TOOL_ARGS: dict[str, type[Args]] = {
    "get_pipeline_context": GetPipelineContext,
    "get_job_log_excerpt": GetJobLogExcerpt,
    "get_changes": GetChanges,
    "search_past_incidents": SearchPastIncidents,
    "get_runbook": GetRunbook,
    "get_pod_status": GetPodStatus,
    "get_pod_events": GetPodEvents,
    "get_previous_logs": GetPreviousLogs,
    "get_metric": GetMetric,
    "get_rollout": GetRollout,
}

TOOL_DESCRIPTIONS = {
    "get_pipeline_context": "status, ref, commits and failed jobs of the investigated pipeline",
    "get_job_log_excerpt": "error lines with context plus the tail of one job's log",
    "get_changes": "commits between two SHAs up to the incident time",
    "search_past_incidents": "past incidents of an in-scope service, as leads only",
    "get_runbook": "the best matching approved runbook for a service and symptom",
    "get_pod_status": "phase, node, containers, restart counts and last termination of the alerted pod",
    "get_pod_events": "Kubernetes events of the alerted pod, its node and workload up to the alert time",
    "get_previous_logs": "error lines with context plus the tail of the previous (crashed) container's log",
    "get_metric": "one fixed metric of the alerted pod over the 2 hours before the alert: "
    + "; ".join(f"{k} = {v}" for k, v in METRICS.items()),
    "get_rollout": "revisions and images of the alerted workload up to the alert time",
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
    withheld_lines: int = 0


def _time(value: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return t if t is not None and t.tzinfo is not None else None


LOG_TIMESTAMP = re.compile(
    r"^\s*\[?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)


def cut_log_after(log: str, until: datetime) -> tuple[str, int]:
    """Drop log lines whose leading timestamp is after `until`, plus the untimestamped lines that follow them.

    Timestamps without a zone count as UTC.
    """
    kept, dropped = [], 0
    late = False
    for line in log.split("\n"):
        m = LOG_TIMESTAMP.match(line)
        if m:
            try:
                t = datetime.fromisoformat(m.group(1).replace(" ", "T"))
                late = (t if t.tzinfo else t.replace(tzinfo=UTC)) > until
            except ValueError:
                pass
        if late:
            dropped += 1
            continue
        kept.append(line)
    return "\n".join(kept), dropped


def finished_before(value: Any, until: datetime) -> bool:
    """A missing or zone-less time is unknown, so it does not count as before `until`."""
    t = _time(value)
    return t is not None and t <= until


CUT_MARKER = "\n[... cut ...]\n"


def keep_head_and_tail(text: str, limit: int) -> str:
    """Logs carry the first error near the start and the summary at the end; keep both."""
    if len(text) <= limit:
        return text
    room = max(0, limit - len(CUT_MARKER))
    head = room // 2
    return text[:head] + CUT_MARKER + text[len(text) - (room - head) :]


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
        self._pipeline_shas: set[str] = set()
        self.evidence: dict[str, Evidence] = {}
        self.failed_checks: list[FailedCheck] = []

    def _deny(self, tool: str, reason: str) -> ToolDenied:
        name = tool if tool in TOOL_ARGS else "unknown"
        self.failed_checks.append(FailedCheck(tool=name, reason=f"denied: {reason}"))
        if self._on_call:
            self._on_call(name, "denied", 0.0)
        return ToolDenied(reason)

    def _validate(self, tool: str, args: dict[str, Any]) -> Args:
        if tool not in TOOL_ARGS or tool not in self.scope.allowed_tools:
            raise self._deny(tool, "tool is not allowed")
        try:
            parsed = TOOL_ARGS[tool].model_validate(args)
        except ValidationError as exc:
            known = TOOL_ARGS[tool].model_fields
            fields = ", ".join(
                sorted(
                    {
                        str(e["loc"][0]) if e["loc"] and e["loc"][0] in known else "unexpected field"
                        for e in exc.errors()
                    }
                )
            )
            raise self._deny(tool, f"invalid arguments ({fields})") from None
        values = parsed.model_dump()
        if "project_id" in values and values["project_id"] != self.scope.project_id:
            raise self._deny(tool, "project is outside the investigation scope")
        if "pipeline_id" in values and values["pipeline_id"] != self.scope.pipeline_id:
            raise self._deny(tool, "pipeline is outside the investigation scope")
        if "service" in values and values["service"] not in self.scope.services:
            raise self._deny(tool, "service is outside the investigation scope")
        if "pod" in values and values["pod"] != self.scope.pod:
            raise self._deny(tool, "pod is outside the investigation scope")
        if "workload" in values and values["workload"] != self.scope.workload:
            raise self._deny(tool, "workload is outside the investigation scope")
        if isinstance(parsed, GetChanges) and not all(
            any(known.startswith(sha) for known in self._pipeline_shas)
            for sha in (parsed.before, parsed.after)
        ):
            raise self._deny(
                tool, "commit range must use the pipeline's own commits (read pipeline context first)"
            )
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
                lambda: self._fetch(parsed), self._budget.planning_timeout_for(self._limits.source_timeout_s)
            )
        except ToolDenied as exc:
            raise self._deny(tool, str(exc)) from None
        except SourceUnsupported as exc:
            status, detail = EvidenceStatus.UNSUPPORTED, str(exc)
        except SourceUnavailable as exc:
            status, detail = EvidenceStatus.UNAVAILABLE, str(exc)
        except TimeoutError as exc:
            status, detail = EvidenceStatus.TIMEOUT, str(exc)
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
            withheld_lines = fetched.withheld_lines + cleaned.withheld_lines
            if fetched.withheld or cleaned.text is None:
                status, detail = EvidenceStatus.WITHHELD, fetched.withheld or cleaned.withheld_reason
            else:
                content = cleaned.text
                truncated = not fetched.complete or cleaned.cut
                if withheld_lines:
                    detail = f"{withheld_lines} line(s) withheld by data policy"
                if len(content) > self._limits.max_evidence_chars:
                    content = keep_head_and_tail(content, self._limits.max_evidence_chars)
                    truncated = True
        if detail is not None:
            detail = self._sanitizer.clean(detail).text or "detail withheld"
        if status is not EvidenceStatus.OK:
            self.failed_checks.append(FailedCheck(tool=tool, reason=f"{status.value}: {detail}"))
        evidence = Evidence(
            evidence_id=f"ev-{self.scope.investigation_id[:8]}-{len(self.evidence) + 1:02d}",
            investigation_id=self.scope.investigation_id,
            tool=tool,
            source_ref=self._sanitizer.clean(
                fetched.source_ref if fetched else f"{tool}:{parsed.model_dump_json()}"
            ).text
            or "withheld",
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

    def _after_incident(self, value: Any) -> bool:
        return not finished_before(value, self.scope.time_until)

    def _fetch(self, args: Args) -> Fetched:
        src = self._source
        match args:
            case GetPipelineContext(project_id=p, pipeline_id=pl):
                data = src.pipeline(p, pl)
                self._pipeline_shas = {str(x) for x in (data.get("sha"), data.get("before_sha")) if x}
                bridges = [b for b in data.get("failed_bridges", []) if isinstance(b, dict)]
                failed_now = [j for j in data.get("jobs", []) if j.get("status") == "failed"]
                allowed = [j for j in failed_now if j.get("allow_failure")]
                all_failed = [j for j in failed_now if not j.get("allow_failure")]
                failed = sorted(
                    (j for j in all_failed if not self._after_incident(j.get("finished_at"))),
                    key=lambda j: (str(j.get("finished_at") or ""), j.get("id") or 0),
                )
                shown = failed[: self._limits.max_failed_jobs]
                body = {
                    k: data.get(k) for k in ("id", "status", "ref", "sha", "before_sha", "created_at")
                } | {
                    "failed_jobs": [
                        {k: j.get(k) for k in ("id", "name", "stage", "failure_reason", "finished_at")}
                        for j in shown
                    ],
                    "failed_jobs_total": len(failed),
                    "failed_jobs_after_incident_time": len(all_failed) - len(failed),
                    "failed_jobs_allowed_to_fail": len(allowed),
                    "failed_downstream_pipelines": [
                        bridge for bridge in bridges if not self._after_incident(bridge.get("finished_at"))
                    ],
                    "failed_downstream_after_incident_time": sum(
                        self._after_incident(bridge.get("finished_at")) for bridge in bridges
                    ),
                    "job_list_incomplete": bool(data.get("jobs_truncated")),
                }
                return Fetched(
                    json.dumps(body, indent=1),
                    f"project/{p}/pipelines/{pl}",
                    safe_reference_url(data["web_url"]) if data.get("web_url") else None,
                    _time(data.get("created_at")),
                    complete=len(shown) == len(failed) and not data.get("jobs_truncated"),
                )
            case GetJobLogExcerpt(project_id=p, job_id=j):
                job = src.job(p, j)
                if job.get("pipeline_id") != self.scope.pipeline_id or job.get("project_id") != p:
                    raise ToolDenied("job does not belong to the investigated pipeline")
                ref = f"project/{p}/jobs/{j}"
                if self._after_incident(job.get("finished_at")):
                    return Fetched("job finished after the incident time; log excluded", ref)
                return self._log(src.job_log(p, j), ref, _time(job.get("finished_at")))
            case GetChanges(project_id=p, before=b, after=a):
                listed = src.changes(p, b, a)
                list_cut = any(c.get("list_truncated") for c in listed)
                changes = [c for c in listed if not c.get("list_truncated")]
                kept = [c for c in changes if self._in_time(c.get("committed_at"))]
                lines = [f"{c.get('sha')} {c.get('committed_at')} {c.get('title')}" for c in kept]
                if len(kept) < len(changes):
                    lines.append(
                        f"[{len(changes) - len(kept)} change(s) undated or after incident time excluded]"
                    )
                if list_cut:
                    lines.append("[older commits not listed: the range is longer than the source returns]")
                return Fetched(
                    "\n".join(lines) or "no changes in range",
                    f"project/{p}/compare/{b}...{a}",
                    complete=not list_cut,
                )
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
                if not hit.updated or hit.updated >= self.scope.time_until.astimezone(UTC).date().isoformat():
                    return Fetched(
                        f"runbook {hit.name} has no update date or was updated on/after the incident day; "
                        "excluded",
                        f"runbooks/{hit.name}",
                    )
                header = f"runbook {hit.name} version {hit.version} updated {hit.updated}"
                return Fetched(f"{header}\n{hit.text}", f"runbooks/{hit.name}@{hit.version}")
            case GetPodStatus(pod=pod):
                return self._pod_status(pod)
            case GetPodEvents(pod=pod):
                return self._events(pod)
            case GetPreviousLogs(pod=pod, container=c):
                ref = f"k8s/{self._namespace}/pods/{pod}/log?container={c}&previous=true"
                ended = self._last_termination(pod, c)
                if ended is None:
                    return Fetched(
                        "the previous container ended undated or after the alert; log excluded", ref
                    )
                return self._log(src.previous_log(self._namespace, pod, c), ref, ended)
            case GetMetric(pod=pod, name=name):
                end = self.scope.time_until
                points = src.metric(self._namespace, pod, name, end - METRIC_WINDOW, end)
                in_window = [
                    pt
                    for pt in points
                    if isinstance(pt, list | tuple)
                    and len(pt) == 2
                    and isinstance(pt[1], int | float)
                    and self._in_window(pt[0])
                ]
                lines = [f"{t} {v}" for t, v in in_window] or ["no data points in the window"]
                return Fetched(
                    f"{name}: {METRICS[name]}\n" + "\n".join(lines),
                    f"k8s/{self._namespace}/metrics/{name}?pod={pod}",
                )
            case GetRollout(workload=w):
                revisions = [r for r in src.rollouts(self._namespace, w) if isinstance(r, dict)]
                kept = [r for r in revisions if self._in_time(r.get("created_at"))]
                lines = [f"revision {r.get('revision')} {r.get('created_at')} {r.get('image')}" for r in kept]
                if len(kept) < len(revisions):
                    lines.append(
                        f"[{len(revisions) - len(kept)} revision(s) undated or after the alert excluded]"
                    )
                return Fetched("\n".join(lines) or "no revisions", f"k8s/{self._namespace}/rollouts/{w}")
        raise ToolDenied("unknown tool arguments")

    @property
    def _namespace(self) -> str:
        if self.scope.namespace is None:
            raise ToolDenied("not an alert investigation")
        return self.scope.namespace

    def _in_window(self, value: Any) -> bool:
        t = _time(value)
        return t is not None and self.scope.time_until - METRIC_WINDOW <= t <= self.scope.time_until

    def _log(self, raw_log: str, ref: str, source_time: datetime | None) -> Fetched:
        raw, late = cut_log_after(raw_log, self.scope.time_until)
        cleaned = self._sanitizer.clean(raw)
        if cleaned.text is None:
            return Fetched("", ref, withheld=cleaned.withheld_reason)
        text, cut = log_excerpt(cleaned.text)
        if late:
            text += f"\n[{late} log line(s) after incident time removed]"
        return Fetched(
            text,
            ref,
            None,
            source_time,
            not (cut or cleaned.cut or LOG_HEAD_CUT in raw),
            redactions=cleaned.redactions,
            withheld_lines=cleaned.withheld_lines,
        )

    def _last_termination(self, pod: str, container: str) -> datetime | None:
        for c in self._source.pod(self._namespace, pod).get("containers", []):
            if isinstance(c, dict) and c.get("name") == container:
                last = c.get("last_state")
                ended = _time(last.get("finished_at")) if isinstance(last, dict) else None
                return ended if ended is not None and ended <= self.scope.time_until else None
        raise SourceUnavailable(f"container {container}: not found")

    def _repeats(self, event: dict[str, Any]) -> str:
        """`time` is the first occurrence; a count is only shown when the last one is before the alert."""
        last = event.get("last_seen")
        if not last or last == event.get("time"):
            return ""
        if self._in_time(last):
            return f" (seen {event.get('count')} times, last at {last})"
        return " (repeated; occurrences after the alert are not shown)"

    def _pod_status(self, pod: str) -> Fetched:
        data = self._source.pod(self._namespace, pod)
        containers = []
        for c in (c for c in data.get("containers", []) if isinstance(c, dict)):
            item = {k: c.get(k) for k in ("name", "image", "restart_count", "memory_limit", "state")}
            last = c.get("last_state")
            if not isinstance(last, dict):
                item["last_state"] = "no previous termination recorded"
            elif self._after_incident(last.get("finished_at")):
                item["last_state"] = "termination undated or after the alert time; excluded"
            elif isinstance(last, dict):
                item["last_state"] = {
                    k: last.get(k) for k in ("reason", "exit_code", "started_at", "finished_at")
                }
            containers.append(item)
        body = {k: data.get(k) for k in ("name", "phase", "node")} | {
            "containers": containers,
            "note": "phase, node, image, memory_limit, state and restart_count are the values when read, "
            "which can be after the alert; only last_state is cut at the alert time",
        }
        return Fetched(json.dumps(body, indent=1), f"k8s/{self._namespace}/pods/{pod}")

    def _events(self, pod: str) -> Fetched:
        events = [e for e in self._source.events(self._namespace, pod) if isinstance(e, dict)]
        kept = sorted(
            (e for e in events if self._in_time(e.get("time"))),
            key=lambda e: _time(e["time"]) or self.scope.time_until,
        )
        shown = kept[-MAX_EVENTS:]
        lines = [
            f"{e.get('time')} {e.get('type')} {e.get('reason')} {e.get('object')}: {e.get('message')}"
            + self._repeats(e)
            for e in shown
        ]
        if len(kept) < len(events):
            lines.append(f"[{len(events) - len(kept)} event(s) undated or after the alert excluded]")
        return Fetched(
            "\n".join(lines) or "no events",
            f"k8s/{self._namespace}/events?pod={pod}",
            complete=len(shown) == len(kept),
        )
