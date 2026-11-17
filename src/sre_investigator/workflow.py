"""The investigation workflow: one bounded LangGraph loop around scoped, sanitized tools."""

import contextlib
import json
import re
import secrets
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from langsmith.run_helpers import tracing_context
from pydantic import BaseModel, ValidationError

from sre_investigator.config import Settings
from sre_investigator.llm import Model, ModelOutputError, prompt_version
from sre_investigator.models import (
    Conclusion,
    Decision,
    Evidence,
    EvidenceStatus,
    FailedCheck,
    Hypothesis,
    InvestigationInput,
    InvestigationScope,
    Metrics,
    ModelView,
    Observation,
    Reference,
    Report,
    ReportDraft,
    RunStatus,
    ScopeError,
    build_scope,
)
from sre_investigator.policy import Budget, BudgetExceeded, ToolDenied, run_with_timeout
from sre_investigator.rendering import render_json, render_markdown
from sre_investigator.sanitization import POLICY_VERSION, Sanitizer
from sre_investigator.sources import RunbookStore, Source
from sre_investigator.storage import Store
from sre_investigator.tools import LOG_KEYWORDS, TOOL_DESCRIPTIONS, Dispatcher
from sre_investigator.tracing import TraceSink

TASK = (
    "Investigate the failure of the {target} in scope. Separate confirmed observations from hypotheses, "
    "cite evidence ids for every claim and propose the next diagnostic step. If the cause cannot be "
    "determined, say so."
)
OMITTED = "[content omitted for context size; cite by id]"
MAX_REPAIRS = 1
CAUSE_TOOLS = frozenset(
    {"get_job_log_excerpt", "get_changes", "get_previous_logs", "get_pod_events", "get_pod_status"}
)
Phase = Literal["decide", "synthesize"]
NEXT_STEP = {
    RunStatus.BLOCKED: "Fix the blocker ({reason}) and run again.",
    RunStatus.BUDGET_EXCEEDED: "Review the referenced evidence manually, or rerun with a larger budget "
    "({reason}).",
    RunStatus.FAILED: "Check the failure ({reason}) and review the referenced evidence manually.",
    RunStatus.CANCELLED: "The run was cancelled; review the referenced evidence or run again.",
}


class ModelCallError(Exception):
    pass


class State(BaseModel):
    input: InvestigationInput
    next: str = ""
    pending: Decision | None = None
    observations: list[Observation] = []
    hypotheses: list[Hypothesis] = []
    missing: list[str] = []
    repairs: int = 0
    draft: ReportDraft | None = None
    run_status: RunStatus = RunStatus.RUNNING
    termination: str = ""
    notes: list[str] = []
    feedback: list[str] = []


class Ctx:
    def __init__(
        self,
        settings: Settings,
        source: Source,
        model: Model,
        store: Store,
        trace: TraceSink,
        clock: Callable[[], float],
        now: Callable[[], datetime],
        mode: Literal["agent", "baseline"] = "agent",
    ) -> None:
        self.mode = mode
        self.settings = settings
        self.limits = settings.budget
        self.source = source
        self.model = model
        self.store = store
        self.trace = trace
        self.now = now
        self.budget = Budget(self.limits, clock)
        self.sanitizer = Sanitizer(
            secrets.token_bytes(32), settings.pseudonymize_patterns, settings.forbidden_patterns
        )
        self.scope: InvestigationScope | None = None
        self.dispatcher: Dispatcher | None = None
        self.model_failures: list[FailedCheck] = []
        self.tokens: dict[str, int] = {}
        self.initial_ids: set[str] = set()
        self.versions = {
            "app": version("sre-investigator"),
            "prompt": prompt_version(),
            "policy": POLICY_VERSION,
            "model": model.name,
        }

    @property
    def run_id(self) -> str:
        return self.scope.investigation_id if self.scope else ""

    def start(self, scope: InvestigationScope) -> None:
        self.store.start_run(scope, self.versions, self.now())
        self.scope = scope
        self.dispatcher = Dispatcher(
            scope=scope,
            source=self.source,
            runbooks=RunbookStore(self.settings.runbook_root),
            sanitizer=self.sanitizer,
            budget=self.budget,
            limits=self.limits,
            now=self.now,
            on_call=self._on_tool_call,
        )
        self.trace.emit(
            "run_started",
            run_id=scope.investigation_id,
            project_id=scope.project_id,
            source_mode=scope.source_mode,
            model=self.model.name,
            app_version=self.versions["app"],
            prompt_version=self.versions["prompt"],
            policy_version=POLICY_VERSION,
        )

    def _on_tool_call(self, tool: str, status: str, seconds: float) -> None:
        ms = int(seconds * 1000)
        self.store.add_tool_call(self.run_id, tool, status, ms, self.now())
        self.trace.emit("tool_call", run_id=self.run_id, tool=tool, status=status, duration_ms=ms)

    def call_tool(self, tool: str, args: dict[str, Any]) -> Evidence:
        assert self.dispatcher is not None
        ev = self.dispatcher.call(tool, args)
        self.store.add_evidence(ev)
        return ev

    @property
    def evidence(self) -> dict[str, Evidence]:
        return self.dispatcher.evidence if self.dispatcher else {}

    @property
    def failed_checks(self) -> list[FailedCheck]:
        return (self.dispatcher.failed_checks if self.dispatcher else []) + self.model_failures

    def view(self, phase: Phase, feedback: list[str] | tuple[str, ...] = ()) -> ModelView:
        assert self.scope is not None
        items: list[dict[str, Any]] = [
            {
                "evidence_id": e.evidence_id,
                "tool": e.tool,
                "status": e.status.value,
                "source_ref": e.source_ref,
                "source_time": e.source_time.isoformat() if e.source_time else None,
                "truncated": e.truncated,
                "content": e.content if e.status is EvidenceStatus.OK else e.detail,
            }
            for e in self.evidence.values()
        ]
        total = sum(len(i["content"] or "") for i in items)
        leads = sorted(
            (i for i in items if i["evidence_id"] not in self.initial_ids),
            key=lambda i: len(i["content"] or ""),
            reverse=True,
        )
        for item in [*leads, *(i for i in items if i["evidence_id"] in self.initial_ids)]:
            if total <= self.limits.max_context_chars:
                break
            total -= len(item["content"] or "") - len(OMITTED)
            item["content"] = OMITTED
        target: dict[str, Any] = (
            {"namespace": self.scope.namespace, "pod": self.scope.pod, "workload": self.scope.workload}
            if self.scope.pod
            else {"project_id": self.scope.project_id, "pipeline_id": self.scope.pipeline_id}
        )
        return ModelView(
            investigation_id=self.scope.investigation_id,
            phase=phase,
            task=TASK.format(target="restarting pod" if self.scope.pod else "pipeline"),
            scope=target
            | {
                "services": list(self.scope.services),
                "time_until": self.scope.time_until.isoformat(),
                "tools": {t: TOOL_DESCRIPTIONS[t] for t in sorted(self.scope.allowed_tools)},
            },
            evidence=items,
            failed_checks=self.failed_checks,
            budget=self.budget.snapshot(),
            prompt_version=self.versions["prompt"],
            feedback=list(feedback),
        )

    def ask_model(self, phase: Phase, feedback: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
        """One budgeted model call. Usage and cost come from this call's reply, never from shared state."""
        view = self.view(phase, feedback)
        max_tokens = self.limits.max_decide_tokens if phase == "decide" else self.limits.max_output_tokens
        worst = self.model.worst_case_cost(view, max_tokens, phase)
        if phase == "decide" and worst > 0:
            synth_worst = self.model.worst_case_cost(view, self.limits.max_output_tokens, "synthesize")
            if self.budget.cost_left() < worst + synth_worst:
                raise BudgetExceeded("cost")
        if worst > 0:
            self.budget.reserve_cost(worst)
        try:
            self.budget.reserve_model(for_synthesis=phase == "synthesize")
        except BudgetExceeded:
            if worst > 0:
                self.budget.settle_cost(worst, 0.0)
            raise
        call = self.model.decide if phase == "decide" else self.model.synthesize
        started = time.monotonic()
        status = "ok"
        usage: dict[str, int] = {}
        actual: float | None = None
        try:
            reply = run_with_timeout(
                lambda: call(view, max_tokens),
                self.budget.planning_timeout_for(self.limits.model_timeout_s)
                if phase == "decide"
                else self.budget.timeout_for(self.limits.model_timeout_s),
            )
            usage, actual = reply.usage or {}, reply.cost
            return reply.output
        except TimeoutError:
            status = "timeout"
            raise
        except ModelOutputError as exc:
            status = "error"
            usage, actual = exc.usage or {}, exc.cost
            raise ModelCallError(str(exc)[:120]) from exc
        except Exception as exc:
            status = "error"
            raise ModelCallError(type(exc).__name__) from exc
        finally:
            for k, v in usage.items():
                self.tokens[k] = self.tokens.get(k, 0) + v
            if worst > 0:
                self.budget.settle_cost(worst, actual)
            self.trace.emit(
                "model_call",
                run_id=self.run_id,
                kind=phase,
                model=self.model.name,
                status=status,
                duration_ms=int((time.monotonic() - started) * 1000),
                input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"),
            )


def _budget_stop(exc: BudgetExceeded) -> dict[str, Any]:
    return {
        "run_status": RunStatus.BUDGET_EXCEEDED,
        "termination": f"budget: {exc.kind}",
        "next": "synthesize",
    }


def build_graph(ctx: Ctx) -> Any:
    def validate(state: State) -> dict[str, Any]:
        try:
            scope = build_scope(
                state.input, ctx.settings, source_mode=_source_mode(ctx.source), model_mode=ctx.model.name
            )
        except ScopeError as exc:
            ctx.start(_empty_scope(state.input, ctx))
            return {"run_status": RunStatus.BLOCKED, "termination": f"scope: {exc}", "next": "finalize"}
        ctx.start(scope)
        return {"next": "collect"}

    def collect(state: State) -> dict[str, Any]:
        assert ctx.scope is not None
        if ctx.scope.pod:
            return collect_alert(ctx.scope.pod)
        try:
            ev = ctx.call_tool(
                "get_pipeline_context",
                {"project_id": ctx.scope.project_id, "pipeline_id": ctx.scope.pipeline_id},
            )
            ctx.initial_ids.add(ev.evidence_id)
            if ev.status is EvidenceStatus.UNSUPPORTED:
                return {
                    "run_status": RunStatus.BLOCKED,
                    "termination": "source unsupported",
                    "next": "finalize",
                }
            job_ids = []
            context: dict[str, Any] = {}
            if ev.status is EvidenceStatus.OK and ev.content:
                try:
                    context = json.loads(ev.content)
                    job_ids = [int(j["id"]) for j in context.get("failed_jobs", [])]
                except (ValueError, KeyError, TypeError) as exc:
                    note = f"initial context incomplete: unreadable pipeline context ({type(exc).__name__})"
                    return {"notes": [*state.notes, note], "next": "reason"}
            for job_id in job_ids:
                try:
                    log = ctx.call_tool(
                        "get_job_log_excerpt", {"project_id": ctx.scope.project_id, "job_id": job_id}
                    )
                    ctx.initial_ids.add(log.evidence_id)
                except ToolDenied:
                    pass
            if ctx.mode == "baseline":
                before, after = context.get("before_sha"), context.get("sha")
                if before and after:
                    with contextlib.suppress(ToolDenied):
                        ctx.call_tool(
                            "get_changes",
                            {"project_id": ctx.scope.project_id, "before": before, "after": after},
                        )
                symptom = _first_error_symptom(ctx.evidence.values())
                if symptom:
                    with contextlib.suppress(ToolDenied):
                        ctx.call_tool("get_runbook", {"service": ctx.scope.services[0], "symptom": symptom})
                return {"termination": "baseline: single synthesis", "next": "synthesize"}
        except BudgetExceeded as exc:
            return _budget_stop(exc)
        return {"next": "reason"}

    def collect_alert(pod: str) -> dict[str, Any]:
        assert ctx.scope is not None
        try:
            status = ctx.call_tool("get_pod_status", {"pod": pod})
            ctx.initial_ids.add(status.evidence_id)
            if status.status is EvidenceStatus.UNSUPPORTED:
                return {
                    "run_status": RunStatus.BLOCKED,
                    "termination": "source unsupported",
                    "next": "finalize",
                }
            ctx.initial_ids.add(ctx.call_tool("get_pod_events", {"pod": pod}).evidence_id)
            if ctx.mode == "baseline":
                for container in _crashed_containers(status):
                    with contextlib.suppress(ToolDenied):
                        ctx.call_tool("get_previous_logs", {"pod": pod, "container": container})
                for tool, args in (
                    ("get_rollout", {"workload": ctx.scope.workload}),
                    ("get_metric", {"pod": pod, "name": "memory_vs_limit"}),
                ):
                    with contextlib.suppress(ToolDenied):
                        ctx.call_tool(tool, args)
                symptom = _first_error_symptom(ctx.evidence.values())
                if symptom:
                    with contextlib.suppress(ToolDenied):
                        ctx.call_tool("get_runbook", {"service": ctx.scope.services[0], "symptom": symptom})
                return {"termination": "baseline: single synthesis", "next": "synthesize"}
        except BudgetExceeded as exc:
            return _budget_stop(exc)
        return {"next": "reason"}

    def reason(state: State) -> dict[str, Any]:
        if not ctx.budget.can_plan():
            kind = "wall_clock" if ctx.budget.deadline_passed() else "model_calls"
            return _budget_stop(BudgetExceeded(kind))
        try:
            raw = ctx.ask_model("decide", state.feedback)
        except BudgetExceeded as exc:
            return _budget_stop(exc)
        except TimeoutError:
            ctx.model_failures.append(FailedCheck(tool="model", reason="decide: timeout"))
            return {"termination": "model timeout", "next": "synthesize"}
        except ModelCallError as exc:
            ctx.model_failures.append(FailedCheck(tool="model", reason=f"decide: {exc}"))
            return {"termination": "model error", "next": "synthesize"}
        try:
            decision = Decision.model_validate(raw)
        except ValidationError as exc:
            feedback = _feedback(exc, ctx.sanitizer)
            notes = [*state.notes, f"invalid model output in decide phase ({'; '.join(feedback[:3])})"]
            if state.repairs < MAX_REPAIRS:
                return {
                    "repairs": state.repairs + 1,
                    "notes": [*notes[:-1], notes[-1] + ", retried"],
                    "feedback": feedback,
                    "next": "reason",
                }
            return {"notes": notes, "termination": "invalid model output", "next": "synthesize"}
        update: dict[str, Any] = {
            "feedback": [],
            "observations": decision.observations,
            "hypotheses": decision.hypotheses,
            "missing": decision.missing,
        }
        if decision.kind == "finish":
            return update | {"termination": "model finished", "next": "synthesize"}
        return update | {"pending": decision, "next": "check"}

    def check(state: State) -> dict[str, Any]:
        assert state.pending is not None and state.pending.tool is not None
        try:
            ctx.call_tool(state.pending.tool, state.pending.args)
        except ToolDenied:
            pass
        except BudgetExceeded as exc:
            return _budget_stop(exc)
        return {"pending": None, "next": "reason"}

    def synthesize(state: State) -> dict[str, Any]:
        notes = list(state.notes)
        failure = "invalid output"
        feedback: list[str] = []
        for attempt in range(MAX_REPAIRS + 1):
            try:
                raw = ctx.ask_model("synthesize", feedback)
                return {"draft": ReportDraft.model_validate(raw), "next": "finalize"}
            except BudgetExceeded as exc:
                if attempt == 0:
                    notes.append(f"no synthesis: budget {exc.kind}")
                    return {"notes": notes, "run_status": RunStatus.BUDGET_EXCEEDED, "next": "finalize"}
                break
            except ValidationError as exc:
                notes.append(f"invalid model output in synthesis (attempt {attempt + 1})")
                feedback = _feedback(exc, ctx.sanitizer)
            except TimeoutError:
                ctx.model_failures.append(FailedCheck(tool="model", reason="synthesize: timeout"))
                if ctx.budget.deadline_passed():
                    notes.append("no synthesis: wall clock ran out")
                    return {"notes": notes, "run_status": RunStatus.BUDGET_EXCEEDED, "next": "finalize"}
                failure = "timeout"
                break
            except ModelCallError as exc:
                failure = str(exc)
                ctx.model_failures.append(FailedCheck(tool="model", reason=f"synthesize: {exc}"))
                break
        update: dict[str, Any] = {
            "notes": notes,
            "termination": f"synthesis failed: {failure}",
            "next": "finalize",
        }
        if state.run_status is RunStatus.RUNNING:
            update["run_status"] = RunStatus.FAILED
        return update

    def route(state: State) -> str:
        return state.next

    graph = StateGraph(State)
    for name, fn in [
        ("validate", validate),
        ("collect", collect),
        ("reason", reason),
        ("check", check),
        ("synthesize", synthesize),
    ]:
        graph.add_node(name, fn)
    graph.add_node("finalize", lambda s: {})
    graph.add_edge(START, "validate")
    nodes = ["collect", "reason", "check", "synthesize", "finalize"]
    for name in ["validate", "collect", "reason", "check", "synthesize"]:
        graph.add_conditional_edges(name, route, nodes)
    graph.add_edge("finalize", END)
    return graph.compile()


def _crashed_containers(status: Evidence) -> list[str]:
    if status.status is not EvidenceStatus.OK or not status.content:
        return []
    try:
        containers = json.loads(status.content).get("containers", [])
        return [str(c["name"]) for c in containers if isinstance(c.get("last_state"), dict)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def _first_error_symptom(evidence: Any) -> str:
    for e in evidence:
        if (
            e.tool in ("get_job_log_excerpt", "get_previous_logs")
            and e.status is EvidenceStatus.OK
            and e.content
        ):
            line = next((ln for ln in e.content.splitlines() if LOG_KEYWORDS.search(ln)), "")
            return " ".join(re.sub(r"[^\w .-]", " ", line).split())[:100]
    return ""


def _feedback(exc: ValidationError, sanitizer: Sanitizer) -> list[str]:
    out = []
    for e in exc.errors(include_input=False)[:10]:
        where = ".".join(str(x) for x in e["loc"])[:80] or "output"
        out.append(sanitizer.clean(f"{where}: {e['msg']}"[:200]).text or "invalid field")
    return out


def _source_mode(source: Source) -> Literal["fixtures", "live"]:
    return "live" if source.kind == "live" else "fixtures"


def _empty_scope(inp: InvestigationInput, ctx: Ctx) -> InvestigationScope:
    return InvestigationScope(
        investigation_id=inp.investigation_id,
        project_id=inp.project_id or 0,
        pipeline_id=inp.pipeline_id or 0,
        services=(),
        allowed_tools=frozenset(),
        time_until=inp.incident_time,
        source_mode=_source_mode(ctx.source),
        model_mode=ctx.model.name,
    )


def _check_refs(ids: list[str], usable: dict[str, Evidence], notes: list[str], what: str) -> list[str]:
    kept = []
    for i in ids:
        if i not in usable:
            notes.append(f"{what}: dropped unknown evidence id {i!r}")
        elif usable[i].status is not EvidenceStatus.OK:
            notes.append(f"{what}: evidence {i} is {usable[i].status.value} and cannot support a claim")
        else:
            kept.append(i)
    return kept


def _known_refs(ids: list[str], evidence: dict[str, Evidence], notes: list[str]) -> list[str]:
    for i in ids:
        if i not in evidence:
            notes.append(f"hypothesis: dropped unknown contradicting evidence id {i!r}")
    return [i for i in ids if i in evidence]


def _validated(draft: ReportDraft, evidence: dict[str, Evidence], notes: list[str]) -> ReportDraft:
    observations = []
    for o in draft.observations:
        ids = _check_refs(o.evidence_ids, evidence, notes, "observation")
        if ids:
            observations.append(o.model_copy(update={"evidence_ids": ids}))
        else:
            notes.append(f"observation dropped (no valid evidence): {o.statement[:60]!r}")
    hypotheses = [
        h.model_copy(
            update={
                "supporting": _check_refs(h.supporting, evidence, notes, "hypothesis"),
                "contradicting": _known_refs(h.contradicting, evidence, notes),
            }
        )
        for h in draft.hypotheses
    ]
    conclusion = draft.conclusion
    supported = [h for h in hypotheses if any(evidence[i].tool in CAUSE_TOOLS for i in h.supporting)]
    unopposed = [h for h in supported if not h.contradicting]
    if conclusion is Conclusion.SUPPORTED_CAUSE and len(unopposed) != 1:
        conclusion = Conclusion.SUSPECTED_CAUSE if supported else Conclusion.INCONCLUSIVE
        notes.append(
            f"conclusion downgraded from supported_cause to {conclusion.value}: needs exactly one "
            "hypothesis backed by log, change or pod evidence and not contradicted"
        )
    if conclusion is Conclusion.SUSPECTED_CAUSE and not supported:
        conclusion = Conclusion.INCONCLUSIVE
        notes.append(
            "conclusion downgraded from suspected_cause to inconclusive: no hypothesis is backed by "
            "log, change or pod evidence"
        )
    return draft.model_copy(
        update={"observations": observations, "hypotheses": hypotheses, "conclusion": conclusion}
    )


def _clean_text(value: Any, sanitizer: Sanitizer, notes: list[str]) -> Any:
    if isinstance(value, str):
        cleaned = sanitizer.clean(value)
        if cleaned.text is None:
            notes.append("output policy withheld a text field")
            return "[withheld by output policy]"
        if cleaned.redactions:
            notes.append("output policy redacted model text")
        return cleaned.text
    if isinstance(value, list):
        return [_clean_text(v, sanitizer, notes) for v in value]
    if isinstance(value, dict):
        return {k: _clean_text(v, sanitizer, notes) for k, v in value.items()}
    return value


def _limitations(ctx: Ctx) -> list[str]:
    out = [
        "Evidence ids are checked for existence and ownership, not for whether they really support a claim.",
        "Time correlation is not proof of cause. Unavailable sources are missing information, not health.",
    ]
    if ctx.model.name == "scripted-fake":
        out.insert(0, "Scripted test model: this report checks the software path, not AI diagnostic quality.")
    if _source_mode(ctx.source) == "fixtures":
        out.insert(0, "Synthetic fixture data, not a real incident.")
    return out


def finalize(ctx: Ctx, state: State, wall_ms: int) -> Report:
    notes = list(state.notes)
    status = state.run_status
    if status is RunStatus.RUNNING:
        status = RunStatus.COMPLETED
    evidence = ctx.evidence
    if state.draft is not None and status not in (RunStatus.BLOCKED, RunStatus.FAILED, RunStatus.CANCELLED):
        body: dict[str, Any] = _validated(state.draft, evidence, notes).model_dump()
    else:
        reason = state.termination or status.value
        body = {
            "summary": f"No model synthesis ({reason}). {len(evidence)} evidence item(s) collected; "
            "see references. No diagnosis was made.",
            "conclusion": Conclusion.NOT_EVALUATED,
            "missing_evidence": list(state.missing),
            "next_step": NEXT_STEP.get(status, NEXT_STEP[RunStatus.FAILED]).format(reason=reason),
        }
    body = _clean_text(body, ctx.sanitizer, notes)
    report = Report(
        investigation_id=ctx.run_id or state.input.investigation_id,
        run_status=status,
        conclusion=body.pop("conclusion"),
        mode={"source": _source_mode(ctx.source), "model": ctx.model.name, "workflow": ctx.mode},
        failed_checks=_clean_text([c.model_dump() for c in ctx.failed_checks], ctx.sanitizer, notes),
        references=[
            Reference(
                evidence_id=e.evidence_id,
                tool=e.tool,
                source_ref=e.source_ref,
                ref_url=e.ref_url,
                status=e.status,
            )
            for e in evidence.values()
        ],
        metrics=Metrics(
            tool_calls=ctx.budget.tool_calls,
            model_calls=ctx.budget.model_calls,
            wall_ms=wall_ms,
            input_tokens=ctx.tokens.get("input_tokens"),
            output_tokens=ctx.tokens.get("output_tokens"),
            cost_usd=round(ctx.budget.cost_spent, 6) if ctx.budget.priced_calls else None,
            cost_exact=ctx.budget.cost_exact if ctx.budget.priced_calls else None,
        ),
        limitations=_limitations(ctx),
        validation_notes=notes,
        versions=ctx.versions,
        **body,
    )
    if ctx.scope is not None:
        ctx.store.finish_run(
            ctx.run_id,
            report.run_status,
            report.conclusion,
            state.termination or status.value,
            render_json(report),
            render_markdown(report),
            ctx.now(),
        )
        ctx.trace.emit(
            "run_finished",
            run_id=ctx.run_id,
            run_status=report.run_status.value,
            conclusion=report.conclusion.value,
            termination=state.termination or status.value,
            tool_calls=report.metrics.tool_calls,
            model_calls=report.metrics.model_calls,
            evidence_count=len(evidence),
            redactions=sum(e.redactions for e in evidence.values()),
        )
    return report


def run_investigation(
    inp: InvestigationInput,
    settings: Settings,
    *,
    source: Source,
    model: Model,
    store: Store,
    trace: TraceSink,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    mode: Literal["agent", "baseline"] = "agent",
) -> Report:
    ctx = Ctx(settings, source, model, store, trace, clock, now, mode)
    graph = build_graph(ctx)
    started = time.monotonic()
    state = State(input=inp)
    steps = 2 * settings.budget.max_model_calls + 2 * settings.budget.max_tool_calls + 10
    try:
        with tracing_context(enabled=False):
            for values in graph.stream(state, config={"recursion_limit": steps}, stream_mode="values"):
                state = State.model_validate(values)
    except KeyboardInterrupt:
        state = state.model_copy(
            update={"run_status": RunStatus.CANCELLED, "termination": "cancelled", "draft": None}
        )
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        where = f"{frame.filename.rsplit('/', 1)[-1]}:{frame.lineno}"
        state = state.model_copy(
            update={
                "run_status": RunStatus.FAILED,
                "termination": f"error: {type(exc).__name__} at {where}",
                "draft": None,
            }
        )
    return finalize(ctx, state, int((time.monotonic() - started) * 1000))
