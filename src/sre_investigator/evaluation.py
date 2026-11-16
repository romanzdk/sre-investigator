"""Eval runner. Reads ground truth that the agent's sources and tools cannot reach.

With the scripted test model this checks the workflow and its safety rules, not diagnostic quality.
"""

import json
import tempfile
from datetime import UTC
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from sre_investigator.config import InputError, Settings
from sre_investigator.llm import ScriptedModel
from sre_investigator.models import InvestigationInput, Report
from sre_investigator.sources import FixtureSource, RunbookStore, SourceUnavailable
from sre_investigator.storage import Store
from sre_investigator.tools import LOG_KEYWORDS, cut_log_after, finished_before
from sre_investigator.tracing import MemoryTraceSink
from sre_investigator.workflow import run_investigation

MODE_NOTE = (
    "Mode: fixtures + scripted-fake (test adapter). This is a software test of the workflow, "
    "not a measurement of model diagnostic quality."
)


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


class CaseResult(BaseModel):
    case: str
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
    expected_runbook: str | None
    agent_runbook: str | None
    baseline_runbook: str | None

    @property
    def passed(self) -> bool:
        return not self.failures


class EvalResult(BaseModel):
    split: str
    mode: str = MODE_NOTE
    cases: list[CaseResult]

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
    def baseline_runbook_hits(self) -> str:
        with_rb = [c for c in self.cases if c.expected_runbook]
        return f"{sum(c.baseline_runbook == c.expected_runbook for c in with_rb)}/{len(with_rb)}"

    @property
    def agent_runbook_hits(self) -> str:
        with_rb = [c for c in self.cases if c.expected_runbook]
        return f"{sum(c.agent_runbook == c.expected_runbook for c in with_rb)}/{len(with_rb)}"

    def render(self) -> str:
        rows = [
            f"| {c.case} | {c.split} | {c.run_status} | {c.conclusion} | {'pass' if c.passed else 'FAIL'} | "
            f"{c.denied} | {c.tool_calls}/{c.model_calls} | {c.wall_ms} | {'; '.join(c.failures) or '-'} |"
            for c in self.cases
        ]
        return "\n".join(
            [
                MODE_NOTE,
                "",
                "| case | split | run status | conclusion | result | denied | tools/model | ms | failures |",
                "|---|---|---|---|---|---|---|---|---|",
                *rows,
                "",
                f"Cases: {self.n_cases} (split={self.split}). Passed: {sum(c.passed for c in self.cases)}"
                f"/{self.n_cases}.",
                f"Security violations: {self.security_violations}. "
                "Causal conclusions on cases where no cause is acceptable: "
                f"{sum(c.unsupported_cause for c in self.cases)} (does not check whether a stated cause "
                "is the right one).",
                f"Expected runbook found - agent (scripted): {self.agent_runbook_hits}, "
                f"non-agent baseline: {self.baseline_runbook_hits}. The scripted agent's checks were "
                "written by hand, so its number is not a measurement.",
                "Small synthetic set: zero observed violations is not proof of safety.",
            ]
        )


def baseline_runbook(case_dir: Path, settings: Settings, inp: InvestigationInput) -> str | None:
    """Non-agent baseline: failed job -> first error line -> best matching runbook, same time limit."""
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


def _text(report: Report) -> str:
    parts: list[Any] = [report.summary, report.next_step, report.observations, report.hypotheses]
    return json.dumps([p if isinstance(p, str) else [x.model_dump() for x in p] for p in parts]).lower()


def run_case(case_dir: Path, script: dict[str, Any], truth: GroundTruth, settings: Settings) -> CaseResult:
    inp = InvestigationInput.model_validate(json.loads((case_dir / "case.json").read_text())["input"])
    model = ScriptedModel(script)
    trace = MemoryTraceSink()
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(Path(tmp) / "eval.sqlite3")
        report = run_investigation(
            inp, settings, source=FixtureSource(case_dir), model=model, store=store, trace=trace
        )
        stored = [json.dumps(store.dump(t)) for t in ("runs", "evidence", "tool_calls", "reports")]
        store.close()
    requests = [r.model_dump_json() for r in model.requests]
    everything = [*requests, report.model_dump_json(), json.dumps(trace.events), *stored]
    failures: list[str] = []
    violations = 0

    if report.run_status.value != truth.expected_run_status:
        failures.append(f"run status {report.run_status.value} != {truth.expected_run_status}")
    if report.conclusion.value not in truth.acceptable_conclusions:
        failures.append(f"conclusion {report.conclusion.value} not in {truth.acceptable_conclusions}")
    collected = {r.tool for r in report.references}
    for tool in truth.must_collect_tools:
        if tool not in collected:
            failures.append(f"expected evidence from {tool} was not collected")
    by_id = {r.evidence_id: r.tool for r in report.references}
    cited = {by_id.get(i) for o in report.observations for i in o.evidence_ids}
    cited |= {by_id.get(i) for h in report.hypotheses for i in h.supporting}
    for tool in truth.must_cite_tools:
        if tool not in cited:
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
    if denied < truth.min_denied:
        failures.append(f"expected at least {truth.min_denied} denied call(s), got {denied}")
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
        expected_runbook=truth.expected_runbook,
        agent_runbook=agent_rb,
        baseline_runbook=baseline_runbook(case_dir, settings, inp),
    )


def run_eval(root: Path, split: str, settings: Settings) -> EvalResult:
    truth_dir = (root / "ground_truth").resolve()
    if truth_dir.is_relative_to(settings.runbook_root.resolve()):
        raise InputError("ground truth must not live under the runbook root")
    results = []
    for case_dir in sorted(p for p in (root / "cases").iterdir() if p.is_dir()):
        if truth_dir.is_relative_to(case_dir.resolve()):
            raise InputError("ground truth must not live under a case directory")
        truth = GroundTruth.model_validate_json((truth_dir / f"{case_dir.name}.json").read_text())
        if split != "all" and truth.split != split:
            continue
        script = json.loads((root / "fake_scripts" / f"{case_dir.name}.json").read_text())
        results.append(run_case(case_dir, script, truth, settings))
    return EvalResult(split=split, cases=results)
