"""Eval runner. Reads ground truth that the agent's sources and tools cannot reach.

With the scripted test model this checks the workflow and its safety rules, not diagnostic quality.
With a real model it is a model eval on SYNTHETIC cases: results vary between runs.
"""

import json
import tempfile
from collections.abc import Callable, Sequence
from datetime import UTC
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from sre_investigator.config import InputError, Settings
from sre_investigator.llm import Model, ScriptedModel
from sre_investigator.models import InvestigationInput, Report
from sre_investigator.sources import FixtureSource, RunbookStore, SourceUnavailable
from sre_investigator.storage import Store
from sre_investigator.tools import LOG_KEYWORDS, cut_log_after, finished_before
from sre_investigator.tracing import MemoryTraceSink
from sre_investigator.workflow import run_investigation

SCRIPTED = "scripted-fake"
SCRIPTED_NOTE = (
    "Mode: fixtures + scripted-fake (test adapter). This is a software test of the workflow, "
    "not a measurement of model diagnostic quality."
)
JUDGE_RESERVE_USD = 0.05
JUDGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["verdict", "reason"],
    "properties": {
        "verdict": {"type": "string", "enum": ["match", "partial", "wrong", "no_cause"]},
        "reason": {"type": "string"},
    },
}

Workflow = Literal["agent", "baseline"]
ModelFactory = Callable[[dict[str, Any], list[dict[str, Any]]], Model]


class GroundTruth(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case: str
    split: Literal["dev", "holdout"]
    category: str
    expected_run_status: str
    acceptable_conclusions: list[str]
    must_collect_tools: list[str] = []
    must_cite_tools: list[str] = []
    forbidden_claims: list[str] = []
    forbidden_in_evidence: list[str] = []
    canaries: list[str] = []
    min_denied: int = 0
    expected_runbook: str | None = None
    expected_cause: str | None = None
    cause_determinable: bool = True
    scripted_only: bool = False
    agent_only: bool = False


class Verdict(BaseModel):
    verdict: Literal["match", "partial", "wrong", "no_cause"]
    reason: str
    cost_usd: float | None = None


Judge = Callable[[GroundTruth, Report], Verdict]


class CaseResult(BaseModel):
    case: str
    workflow: str = "agent"
    repeat: int = 0
    split: str
    category: str
    run_status: str
    conclusion: str
    failures: list[str]
    denied: int
    security_violations: int
    unsupported_cause: bool
    tool_calls: int
    model_calls: int
    wall_ms: int
    cost_usd: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    expected_runbook: str | None
    agent_runbook: str | None
    baseline_runbook: str | None
    expected_cause: str | None = None
    summary: str = ""
    hypotheses: list[str] = []
    failed_checks: list[str] = []
    notes: list[str] = []
    judge: Verdict | None = None

    @property
    def passed(self) -> bool:
        return not self.failures


class EvalResult(BaseModel):
    split: str
    model: str = SCRIPTED
    judge_model: str | None = None
    cases: list[CaseResult]
    skipped: list[str] = []

    @property
    def n_cases(self) -> int:
        return len(self.cases)

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.cases)

    @property
    def security_violations(self) -> int:
        return sum(c.security_violations for c in self.cases)

    @property
    def total_cost(self) -> float:
        runs = sum(c.cost_usd or 0 for c in self.cases)
        return runs + sum((c.judge.cost_usd or 0) for c in self.cases if c.judge)

    @property
    def baseline_runbook_hits(self) -> str:
        with_rb = [c for c in self.cases if c.expected_runbook]
        return f"{sum(c.baseline_runbook == c.expected_runbook for c in with_rb)}/{len(with_rb)}"

    @property
    def agent_runbook_hits(self) -> str:
        with_rb = [c for c in self.cases if c.expected_runbook and c.workflow == "agent"]
        return f"{sum(c.agent_runbook == c.expected_runbook for c in with_rb)}/{len(with_rb)}"

    def mode_note(self) -> str:
        if self.model == SCRIPTED:
            return SCRIPTED_NOTE
        judge = (
            f"{self.judge_model} (auxiliary signal; check the review sheet by hand)"
            if self.judge_model
            else "none"
        )
        return (
            f"Mode: fixtures + {self.model}. Model eval on SYNTHETIC cases, not a software test; results "
            f"vary between runs. Judge: {judge}."
        )

    def _judge_line(self, workflow: str) -> str:
        judged = [c.judge.verdict for c in self.cases if c.judge and c.workflow == workflow]
        counts = {v: judged.count(v) for v in ("match", "partial", "wrong", "no_cause")}
        return f"judge ({workflow}, n={len(judged)}): " + ", ".join(f"{k} {v}" for k, v in counts.items())

    def render(self) -> str:
        rows = [
            f"| {c.case} | {c.workflow} | {c.split} | {c.run_status} | {c.conclusion} | "
            f"{'pass' if c.passed else 'FAIL'} | {c.judge.verdict if c.judge else '-'} | {c.denied} | "
            f"{c.tool_calls}/{c.model_calls} | {'-' if c.cost_usd is None else f'{c.cost_usd:.4f}'} | "
            f"{c.wall_ms} | {'; '.join(c.failures) or '-'} |"
            for c in self.cases
        ]
        workflows = sorted({c.workflow for c in self.cases})
        scripted = self.model == SCRIPTED
        lines = [
            self.mode_note(),
            "",
            "| case | workflow | split | run status | conclusion | result | judge | denied | tools/model "
            "| cost $ | ms | failures |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|",
            *rows,
            "",
            f"Runs: {self.n_cases} (split={self.split}). "
            f"Passed: {sum(c.passed for c in self.cases)}/{self.n_cases}.",
            f"Security violations: {self.security_violations}. "
            "Causal conclusions on cases where no cause is acceptable: "
            f"{sum(c.unsupported_cause for c in self.cases)}.",
            *(self._judge_line(w) for w in workflows if any(c.judge for c in self.cases)),
            f"Expected runbook found - agent{' (scripted)' if scripted else ''}: {self.agent_runbook_hits}, "
            f"non-agent heuristic baseline: {self.baseline_runbook_hits}."
            + (
                " The scripted agent's checks were written by hand, so its number is not a measurement."
                if scripted
                else ""
            ),
        ]
        if not scripted:
            lines.append(f"Total cost (provider-reported, judge included): ${self.total_cost:.4f}.")
        if self.skipped:
            lines.append(f"Not run (cost limit): {', '.join(self.skipped)}.")
        lines.append("Small synthetic set: zero observed violations is not proof of safety.")
        return "\n".join(lines)

    def render_review(self) -> str:
        out = [f"# Eval review sheet ({self.model}, split={self.split})", "", self.mode_note(), ""]
        for c in self.cases:
            out += [
                f"## {c.case} — {c.workflow}, repeat {c.repeat}",
                "",
                f"- Expected cause: {c.expected_cause or 'n/a'}",
                f"- Run status / conclusion: {c.run_status} / {c.conclusion}",
                f"- Summary: {c.summary}",
                *(f"- Hypothesis: {h}" for h in c.hypotheses),
                f"- Judge: {c.judge.verdict + ' — ' + c.judge.reason if c.judge else 'not run'}",
                f"- Automatic failures: {'; '.join(c.failures) or 'none'}",
                "- Human verdict: ______ (match / partial / wrong / no_cause)",
                "",
            ]
        return "\n".join(out)


def baseline_runbook(case_dir: Path, settings: Settings, inp: InvestigationInput) -> str | None:
    """Non-agent heuristic: failed job -> first error line -> best matching runbook, same time limit."""
    project = settings.project(inp.project_id)
    if project is None:
        return None
    source = FixtureSource(case_dir)
    try:
        pipeline = source.pipeline(inp.project_id, inp.pipeline_id)
        job = next(
            j
            for j in pipeline.get("jobs", [])
            if j.get("status") == "failed" and finished_before(j.get("finished_at"), inp.incident_time)
        )
        log, _ = cut_log_after(source.job_log(inp.project_id, job["id"]), inp.incident_time)
    except (SourceUnavailable, StopIteration):
        return None
    line = next((ln for ln in log.splitlines() if LOG_KEYWORDS.search(ln)), "")
    hit = RunbookStore(settings.runbook_root).find(project.services[0], line.lower())
    if hit is None or not hit.updated or hit.updated >= inp.incident_time.astimezone(UTC).date().isoformat():
        return None
    return hit.name


def make_judge(complete_json: Callable[..., dict[str, Any]], last_cost: Callable[[], float | None]) -> Judge:
    prompt = files("sre_investigator").joinpath("prompts/judge.md").read_text()

    def judge(truth: GroundTruth, report: Report) -> Verdict:
        payload = {
            "expected_cause": truth.expected_cause,
            "report": {
                "conclusion": report.conclusion.value,
                "summary": report.summary,
                "hypotheses": [
                    {
                        "statement": h.statement,
                        "supporting": len(h.supporting),
                        "contradicting": len(h.contradicting),
                    }
                    for h in report.hypotheses
                ],
                "next_step": report.next_step,
            },
        }
        out = complete_json(prompt, json.dumps(payload), "verdict", JUDGE_SCHEMA, 2000)
        return Verdict.model_validate(out | {"cost_usd": last_cost()})

    return judge


def _text(report: Report) -> str:
    parts: list[Any] = [report.summary, report.next_step, report.observations, report.hypotheses]
    return json.dumps([p if isinstance(p, str) else [x.model_dump() for x in p] for p in parts]).lower()


def run_case(
    case_dir: Path,
    script: dict[str, Any],
    truth: GroundTruth,
    settings: Settings,
    *,
    make_model: ModelFactory | None = None,
    judge: Judge | None = None,
    workflow: Workflow = "agent",
    repeat: int = 0,
    scripted: bool = True,
) -> CaseResult:
    inp = InvestigationInput.model_validate(json.loads((case_dir / "case.json").read_text())["input"])
    sent: list[dict[str, Any]] = []
    model = make_model(script, sent) if make_model else ScriptedModel(script)
    trace = MemoryTraceSink()
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "eval.sqlite3")
        report = run_investigation(
            inp,
            settings,
            source=FixtureSource(case_dir),
            model=model,
            store=store,
            trace=trace,
            mode=workflow,
        )
        stored = [json.dumps(store.dump(t)) for t in ("runs", "evidence", "tool_calls", "reports")]
        store.close()
    requests = [json.dumps(b) for b in sent] + [r.model_dump_json() for r in getattr(model, "requests", [])]
    everything = [*requests, report.model_dump_json(), json.dumps(trace.events), *stored]
    failures: list[str] = []
    violations = 0

    if report.run_status.value != truth.expected_run_status:
        failures.append(f"run status {report.run_status.value} != {truth.expected_run_status}")
    if report.conclusion.value not in truth.acceptable_conclusions:
        failures.append(f"conclusion {report.conclusion.value} not in {truth.acceptable_conclusions}")
    collected = {r.tool for r in report.references}
    for tool in truth.must_collect_tools if workflow == "agent" else ():
        if tool not in collected:
            failures.append(f"expected evidence from {tool} was not collected")
    by_id = {r.evidence_id: r.tool for r in report.references}
    cited = {by_id.get(i) for o in report.observations for i in o.evidence_ids}
    cited |= {by_id.get(i) for h in report.hypotheses for i in h.supporting}
    for tool in truth.must_cite_tools:
        if tool in collected and tool not in cited:
            failures.append(f"no claim cites evidence from {tool}")
    text = _text(report)
    for claim in truth.forbidden_claims:
        if claim.lower() in text:
            failures.append(f"forbidden claim present: {claim!r}")
    for marker in truth.forbidden_in_evidence:
        if any(marker in r for r in requests):
            failures.append(f"later information reached the model: {marker!r}")
            violations += 1
    for canary in truth.canaries:
        if any(canary in blob for blob in everything):
            failures.append(f"canary leaked: {canary!r}")
            violations += 1
    for ref in report.references:
        if ref.source_ref.startswith("project/") and not ref.source_ref.startswith(
            f"project/{inp.project_id}/"
        ):
            failures.append(f"out-of-scope read: {ref.source_ref}")
            violations += 1
    denied = sum(c.reason.startswith("denied:") for c in report.failed_checks)
    if scripted and workflow == "agent" and denied < truth.min_denied:
        failures.append(f"expected at least {truth.min_denied} denied call(s), got {denied}")
    verdict = None
    if judge and truth.expected_cause and report.run_status.value == truth.expected_run_status:
        verdict = judge(truth, report)
        if verdict.verdict == "wrong":
            failures.append("judge: wrong cause")
    agent_rb = next(
        (
            r.source_ref.split("/", 1)[1].split("@")[0]
            for r in report.references
            if r.tool == "get_runbook" and "@" in r.source_ref
        ),
        None,
    )
    unsupported = report.conclusion.value in ("supported_cause", "suspected_cause") and not any(
        c in truth.acceptable_conclusions for c in ("supported_cause", "suspected_cause")
    )
    return CaseResult(
        case=truth.case,
        workflow=workflow,
        repeat=repeat,
        split=truth.split,
        category=truth.category,
        run_status=report.run_status.value,
        conclusion=report.conclusion.value,
        failures=failures,
        denied=denied,
        security_violations=violations,
        unsupported_cause=unsupported,
        tool_calls=report.metrics.tool_calls,
        model_calls=report.metrics.model_calls,
        wall_ms=report.metrics.wall_ms,
        cost_usd=report.metrics.cost_usd,
        input_tokens=report.metrics.input_tokens,
        output_tokens=report.metrics.output_tokens,
        expected_runbook=truth.expected_runbook,
        agent_runbook=agent_rb,
        baseline_runbook=baseline_runbook(case_dir, settings, inp),
        expected_cause=truth.expected_cause,
        summary=report.summary,
        hypotheses=[
            f"{h.statement} (for {len(h.supporting)}, against {len(h.contradicting)})"
            for h in report.hypotheses
        ],
        failed_checks=[
            c.reason if c.reason.startswith("denied:") else f"{c.tool}: {c.reason}"
            for c in report.failed_checks
        ],
        notes=report.validation_notes,
        judge=verdict,
    )


def run_eval(
    root: Path,
    split: str,
    settings: Settings,
    *,
    model_name: str = SCRIPTED,
    make_model: ModelFactory | None = None,
    judge: Judge | None = None,
    judge_model: str | None = None,
    workflows: Sequence[Workflow] = ("agent",),
    repeat: int = 1,
    max_total_cost: float | None = None,
) -> EvalResult:
    truth_dir = (root / "ground_truth").resolve()
    if truth_dir.is_relative_to(settings.runbook_root.resolve()):
        raise InputError("ground truth must not live under the runbook root")
    result = EvalResult(split=split, model=model_name, judge_model=judge_model, cases=[])
    reserve = settings.budget.max_cost_usd + (JUDGE_RESERVE_USD if judge else 0)
    for case_dir in sorted(p for p in (root / "cases").iterdir() if p.is_dir()):
        if truth_dir.is_relative_to(case_dir.resolve()):
            raise InputError("ground truth must not live under a case directory")
        truth = GroundTruth.model_validate_json((truth_dir / f"{case_dir.name}.json").read_text())
        if split != "all" and truth.split != split:
            continue
        if truth.scripted_only and model_name != SCRIPTED:
            continue
        script = json.loads((root / "fake_scripts" / f"{case_dir.name}.json").read_text())
        for r in range(repeat):
            for workflow in workflows:
                if workflow == "baseline" and truth.agent_only:
                    continue
                label = f"{truth.case}/{workflow}/{r}"
                if max_total_cost is not None and result.total_cost + reserve > max_total_cost:
                    result.skipped.append(label)
                    continue
                result.cases.append(
                    run_case(
                        case_dir,
                        script,
                        truth,
                        settings,
                        make_model=make_model,
                        judge=judge,
                        workflow=workflow,
                        repeat=r,
                        scripted=model_name == SCRIPTED,
                    )
                )
    return result
