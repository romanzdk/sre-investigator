"""Report renderers. V1 only renders; nothing is sent anywhere."""

from sre_investigator.models import Report


def render_json(report: Report) -> str:
    return report.model_dump_json(indent=2)


def _ids(ids: list[str]) -> str:
    return ", ".join(f"`{i}`" for i in ids) or "none"


def _unknown(value: object) -> str:
    return "unknown" if value is None else str(value)


def render_markdown(report: Report) -> str:
    m = report.metrics
    lines = [
        f"# Investigation {report.investigation_id}",
        "",
        f"> Mode: source={report.mode['source']}, model={report.mode['model']}",
        "",
        f"- **Run status:** {report.run_status.value}",
        f"- **Conclusion:** {report.conclusion.value}",
        "",
        "## Summary",
        "",
        report.summary,
        "",
        "## Observations (shown by evidence)",
        "",
        *([f"- {o.statement} [{_ids(o.evidence_ids)}]" for o in report.observations] or ["- none"]),
        "",
        "## Hypotheses (not proven)",
        "",
        *(
            [
                f"- {h.statement}\n  - for: {_ids(h.supporting)}\n  - against: {_ids(h.contradicting)}"
                for h in report.hypotheses
            ]
            or ["- none"]
        ),
        "",
        "## Missing evidence and failed checks",
        "",
        *[f"- missing: {x}" for x in report.missing_evidence],
        *[f"- {c.tool}: {c.reason}" for c in report.failed_checks],
        *(["- none"] if not report.missing_evidence and not report.failed_checks else []),
        "",
        "## Suggested next step (for a human, not executed)",
        "",
        report.next_step,
        "",
        "## References",
        "",
        "| evidence | tool | status | source |",
        "|---|---|---|---|",
        *[
            f"| `{r.evidence_id}` | {r.tool} | {r.status.value} | {r.ref_url or r.source_ref} |"
            for r in report.references
        ],
        "",
        "## Run metrics",
        "",
        f"- tool calls: {m.tool_calls}, model calls: {m.model_calls}, wall time: {m.wall_ms} ms",
        f"- tokens in/out: {_unknown(m.input_tokens)}/{_unknown(m.output_tokens)}",
        f"- cost: {_unknown(m.cost_usd)}",
        "",
        "## Limits of this report",
        "",
        *[f"- {x}" for x in report.limitations],
    ]
    if report.validation_notes:
        lines += ["", "## Validation notes", "", *[f"- {x}" for x in report.validation_notes]]
    lines += ["", "Versions: " + ", ".join(f"{k}={v}" for k, v in sorted(report.versions.items())), ""]
    return "\n".join(lines)
