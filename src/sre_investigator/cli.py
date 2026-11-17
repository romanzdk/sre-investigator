import argparse
import json
import os
import signal
import sys
import tomllib
from collections.abc import Callable
from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

from pydantic import ValidationError

from sre_investigator.cluster import ClusterSource
from sre_investigator.config import InputError, Settings, load_settings
from sre_investigator.gitlab import GitLabSource
from sre_investigator.llm import ScriptedModel
from sre_investigator.models import InvestigationInput, RunStatus
from sre_investigator.openrouter import OpenRouterModel
from sre_investigator.rendering import render_json, render_markdown
from sre_investigator.sources import FixtureSource, LiveSource, Source
from sre_investigator.storage import Store
from sre_investigator.tracing import JsonlTraceSink, purge_trace
from sre_investigator.workflow import run_investigation

EXIT_CODES = {
    RunStatus.COMPLETED: 0,
    RunStatus.FAILED: 1,
    RunStatus.BLOCKED: 2,
    RunStatus.BUDGET_EXCEEDED: 3,
    RunStatus.CANCELLED: 130,
}
USAGE_ERROR = 64


class UsageError(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(USAGE_ERROR, f"error: {message}\n")


def _raise_interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def install_signal_handlers() -> None:
    signal.signal(signal.SIGTERM, _raise_interrupt)


def _parser() -> argparse.ArgumentParser:
    p = Parser(prog="sre-investigator", description="Offline-first investigator for failed pipelines.")
    p.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("SRE_INVESTIGATOR_CONFIG") or "config.example.toml"),
    )
    sub = p.add_subparsers(dest="command", required=True)

    inv = sub.add_parser("investigate", help="run one investigation")
    target = inv.add_mutually_exclusive_group(required=True)
    target.add_argument("--case", type=Path, help="SYNTHETIC fixture case directory")
    target.add_argument("--project", type=int, help="live GitLab pipeline (needs [gitlab] in the config)")
    target.add_argument(
        "--alert", type=Path, help="live pod-restart alert: one Alertmanager alert as JSON (needs [cluster])"
    )
    inv.add_argument("--pipeline", type=int)
    inv.add_argument("--incident-time")
    inv.add_argument(
        "--script", type=Path, help="scripted test-model file (default: evals/fake_scripts/<case>.json)"
    )
    inv.add_argument("--out", type=Path, help="also write <id>.md and <id>.json here")
    inv.add_argument("--model", choices=["scripted", "openrouter"], default="scripted")
    inv.add_argument(
        "--workflow",
        choices=["agent", "baseline"],
        default="baseline",
        help="baseline (default): one model call over a fixed evidence set; agent: the tool loop "
        "(no better on the evals so far, about 4x the cost)",
    )
    inv.add_argument(
        "--allow-real-data",
        action="store_true",
        help="required to send live (non-synthetic) evidence to a real model; needs data-owner approval",
    )

    runs = sub.add_parser("runs", help="list stored runs")
    runs.add_argument("--limit", type=int, default=20)

    purge = sub.add_parser("purge", help="delete stored runs and trace lines older than N days")
    purge.add_argument("--older-than-days", type=int)

    ev = sub.add_parser("eval", help="run the synthetic eval set")
    ev.add_argument("--root", type=Path, default=Path("evals"))
    ev.add_argument("--split", choices=["dev", "holdout", "all"], default="dev")
    ev.add_argument("--out", type=Path, help="write results JSON here, plus <name>.review.md")
    ev.add_argument("--model", choices=["scripted", "openrouter"], default="scripted")
    ev.add_argument("--judge", action="store_true", help="grade causes with an AI judge (openrouter only)")
    ev.add_argument("--baseline", action="store_true", help="also run the one-call non-agent baseline")
    ev.add_argument("--repeat", type=int, default=1)
    ev.add_argument("--max-total-cost", type=float, default=5.0, help="USD cap for one eval run (real model)")
    return p


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def _investigate(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    script: dict[str, object] = {}
    with ExitStack() as stack:
        source: Source
        if args.case:
            case = json.loads((args.case / "case.json").read_text())
            if not isinstance(case, dict) or "input" not in case:
                raise UsageError("case.json has no 'input' section")
            inp = InvestigationInput.model_validate(case["input"])
            source = FixtureSource(args.case)
            script_path = args.script or args.case.parent.parent / "fake_scripts" / f"{args.case.name}.json"
            if args.model == "scripted" and not script_path.is_file():
                raise UsageError(f"scripted test-model file not found: {script_path} (use --script)")
            script = json.loads(script_path.read_text()) if args.model == "scripted" else {}
        elif args.alert:
            if args.model == "openrouter" and not args.allow_real_data:
                raise UsageError(
                    "sending live data to a real model needs --allow-real-data (data-owner approval)"
                )
            inp = InvestigationInput.model_validate({"alert": _read_alert(args.alert)})
            source = _cluster_source(settings)
            if isinstance(source, ClusterSource):
                stack.callback(source.close)
        else:
            if args.pipeline is None or args.incident_time is None:
                raise UsageError("--project needs --pipeline and --incident-time")
            if args.model == "openrouter" and not args.allow_real_data:
                raise UsageError(
                    "sending live data to a real model needs --allow-real-data (data-owner approval)"
                )
            try:
                incident_time = datetime.fromisoformat(args.incident_time)
            except ValueError:
                raise UsageError(f"--incident-time is not an ISO timestamp: {args.incident_time!r}") from None
            inp = InvestigationInput(
                project_id=args.project, pipeline_id=args.pipeline, incident_time=incident_time
            )
            source = _live_source(settings)
            if isinstance(source, GitLabSource):
                stack.callback(source.close)
        model = (
            ScriptedModel(script)
            if args.model == "scripted"
            else _openrouter(settings, _take_secret("OPENROUTER_API_KEY"))
        )
        stack.callback(model.close)
        store = Store(settings.db_path)
        stack.callback(store.close)
        report = run_investigation(
            inp,
            settings,
            source=source,
            model=model,
            store=store,
            trace=JsonlTraceSink(settings.trace_path),
            mode=args.workflow,
        )
    md = render_markdown(report)
    print(md)
    if args.out:
        _write_private(args.out / f"{report.investigation_id}.md", md)
        _write_private(args.out / f"{report.investigation_id}.json", render_json(report))
    return EXIT_CODES[report.run_status]


def _runs(args: argparse.Namespace) -> int:
    with closing(Store(load_settings(args.config).db_path)) as store:
        for r in store.list_runs(args.limit):
            print(
                f"{r['started_at']}  {r['id']}  {r['status']:<15} {r['conclusion'] or '-':<16} "
                f"project={r['project_id']} pipeline={r['pipeline_id']} {r['source_mode']}/{r['model_mode']}"
            )
    return 0


def _purge(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    days = settings.retention_days if args.older_than_days is None else args.older_than_days
    if days < 0:
        raise UsageError("--older-than-days must be 0 or more")
    with closing(Store(settings.db_path)) as store:
        try:
            runs = store.purge(timedelta(days=days))
        finally:
            lines = purge_trace(settings.trace_path, datetime.now(UTC) - timedelta(days=days))
        vacuumed = store.vacuum()
    print(f"purged {runs} run(s) and {lines} trace line(s) older than {days} day(s)")
    if not vacuumed:
        print("VACUUM failed (database busy or disk full): rows are deleted, space not reclaimed.")
    print("Report files written with --out and existing backups are not touched.")
    return 0


def _eval(args: argparse.Namespace) -> int:
    from sre_investigator.evaluation import Workflow, make_judge, run_eval

    if args.split != "dev":
        print(
            "note: holdout cases included; do not tune prompts or scripts on these results", file=sys.stderr
        )
    if args.judge and args.model != "openrouter":
        raise UsageError("--judge needs --model openrouter")
    if args.repeat < 1:
        raise UsageError("--repeat must be 1 or more")
    settings = load_settings(args.config)
    workflows: list[Workflow] = ["agent", "baseline"] if args.baseline else ["agent"]
    if args.model == "scripted":
        result = run_eval(args.root, args.split, settings, workflows=workflows, repeat=args.repeat)
    else:
        key = _take_secret("OPENROUTER_API_KEY")
        judge_client = _openrouter(settings, key) if args.judge else None
        try:
            result = run_eval(
                args.root,
                args.split,
                settings,
                model_name=f"openrouter:{settings.model.name}",
                make_model=lambda script, sent: _openrouter(settings, key, sent.append),
                judge=make_judge(judge_client.complete_json) if judge_client else None,
                judge_model=f"openrouter:{settings.model.name}" if judge_client else None,
                workflows=workflows,
                repeat=args.repeat,
                max_total_cost=args.max_total_cost,
            )
        finally:
            if judge_client:
                judge_client.close()
    print(result.render())
    if args.out:
        _write_private(args.out, result.model_dump_json(indent=2))
        _write_private(args.out.with_suffix(".review.md"), result.render_review())
    return 0 if result.passed else 1


def _take_secret(name: str) -> str:
    """Read a secret once and remove it from the environment so no later code or subprocess inherits it."""
    return os.environ.pop(name, "")


def _live_source(settings: Settings) -> Source:
    if settings.gitlab is None:
        return LiveSource()
    try:
        return GitLabSource(
            settings.gitlab.base_url,
            _take_secret("GITLAB_TOKEN"),
            timeout_s=settings.gitlab.timeout_s,
            max_log_bytes=settings.gitlab.max_log_bytes,
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from None


def _read_alert(path: Path) -> Any:
    """One alert object, or an Alertmanager webhook payload with exactly one alert."""
    data = json.loads(path.read_text())
    if isinstance(data, dict) and "alerts" in data:
        alerts = data["alerts"]
        if not isinstance(alerts, list) or len(alerts) != 1:
            raise UsageError("the alert file must hold exactly one alert")
        data = alerts[0]
    return data


def _cluster_source(settings: Settings) -> Source:
    if settings.cluster is None:
        return LiveSource()
    c = settings.cluster
    try:
        return ClusterSource(
            c.context, c.prometheus_url, timeout_s=c.timeout_s, log_tail_lines=c.log_tail_lines
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from None


def _openrouter(
    settings: Settings, api_key: str, on_request: Callable[[dict[str, Any]], None] | None = None
) -> OpenRouterModel:
    try:
        return OpenRouterModel(
            api_key,
            settings.model.name,
            price_in_per_mtok=settings.model.price_in_per_mtok,
            price_out_per_mtok=settings.model.price_out_per_mtok,
            reasoning_effort=settings.model.reasoning_effort,
            timeout_s=settings.budget.model_timeout_s,
            on_request=on_request,
        )
    except ValueError as exc:
        raise UsageError(str(exc)) from None


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    install_signal_handlers()
    handlers = {"investigate": _investigate, "runs": _runs, "purge": _purge, "eval": _eval}
    try:
        return handlers[args.command](args)
    except (
        UsageError,
        InputError,
        ValidationError,
        json.JSONDecodeError,
        tomllib.TOMLDecodeError,
        FileNotFoundError,
        IsADirectoryError,
        NotADirectoryError,
        PermissionError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return USAGE_ERROR


if __name__ == "__main__":
    sys.exit(main())
