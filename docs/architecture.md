# Architecture

One Python application, one process. No server, queue or background worker.

```text
CLI ──> InvestigationInput (validated)
         │
         ▼
   validate ──(project not configured)──────────────────────────┐
         │ InvestigationScope (frozen, from config only)          │
         ▼                                                        │
   collect: pipeline context + failed job log excerpts            │
         │                                                        │
         ▼                                                        │
   reason ──"check" + tool/args──> check ──> Dispatcher ──> Source │
     ▲   │                           │      (allowlist, scope,    │
     └───┼───────────────────────────┘       budget, timeout,     │
         │ "finish" / budget / error          sanitize, evidence) │
         ▼                                                        │
   synthesize (reserved model call, or none) ─────────────────────┤
                                                                  ▼
                                   finalize: validate references, downgrade
                                   unsupported conclusions, output policy,
                                   store report, trace run_finished
```

## Pieces

- **Scope** (`models.build_scope`) is built only from `config.example.toml`: project, its services, allowed
  tools, and a time limit (`incident_time`). The time limit cuts: failed jobs that finished later or have
  no zoned finish time, log lines whose leading timestamp is later (no zone = UTC) plus the untimestamped
  lines that follow them, changes and past incidents dated later or
  undated, and runbooks with no `updated` date or one on/after the incident day. Current content of a
  runbook or ticket is not versioned, so an edit without a new date is not caught. The model, the alert
  text, a URL in a log or a ticket comment cannot change the scope. The dispatcher also only accepts the investigated pipeline id.
- **Dispatcher** (`tools.Dispatcher.call`) is the only way the investigation reads data (the eval
  baseline reads fixtures directly, outside the agent). For every call it checks the tool
  allowlist, validates arguments with strict Pydantic models (no extra fields, SHA and plain-text patterns),
  checks project / pipeline / service against the scope, refuses an identical repeat, reserves budget,
  runs the source call with a timeout, sanitizes, truncates and returns an `Evidence` envelope. Denials
  are final and recorded; a tool name the model invented is recorded as `unknown`. Only expected source
  errors become `unavailable`/`unsupported`/`timeout` evidence; any other exception is a bug and fails
  the run.
- **Sources** (`sources.py`, `gitlab.py`): `FixtureSource` reads one synthetic case file.
  `GitLabSource` (stage C) reads a live GitLab when the config has a `[gitlab]` section: the pipeline,
  all its jobs (paginated, at most 1000; a longer list is marked incomplete) and failed downstream
  (bridge) pipelines; one job's trace (streamed; over `max_log_bytes` only its start and end are kept
  and the cut is marked; terminal codes, section markers and progress-bar overwrites removed, CRLF
  lines kept); and the commit list of a range (`repository/commits?ref_name=a..b`, titles only, no
  diffs). For merge-request pipelines without a previous commit, the merge base is used. In the
  pipeline context, jobs allowed to fail are counted separately and failed jobs are listed in finish
  order, so the first failure is shown first. `get_changes` only accepts the pipeline's own `sha` and
  `before_sha`. Past incidents are not connected
  (`SourceUnsupported`). Without `[gitlab]`, `LiveSource` raises `SourceUnsupported`, which ends the
  run as `blocked`. There is no fake success.
- **Evidence size:** an excerpt over `max_evidence_chars` keeps its start and its end (first error and
  the final summary) and drops the middle.
- **Model** (`llm.Model`): two methods, `decide` and `synthesize`, returning raw dicts. The workflow
  validates them with `Decision` / `ReportDraft`. This mirrors real structured output, where the model
  can return anything. `ScriptedModel` is a test adapter that replays a script.
- **Model view** (`workflow.Ctx.view`): rebuilt each call from the evidence store, not appended chat
  history. When `max_context_chars` is hit, content is replaced by a placeholder starting with the
  largest follow-up items (runbooks, incidents, changes); the initial pipeline context and failed-job
  logs go last. After invalid output, the retry view carries the validation errors (field paths only).
- **Report validation** (`workflow.finalize`): observations and supporting references that point to
  unknown, foreign or non-ok evidence are dropped with a note; unknown contradicting ids are dropped too,
  while non-ok contradicting ids are kept (conservative: they still block `supported_cause`).
  Only job logs, changes and (for alerts) pod status, pod events and previous container logs can back a
  cause; pipeline context describes the symptom, metrics and rollouts are context, and runbooks and past
  incidents are leads. `supported_cause` needs exactly one hypothesis backed by such evidence with
  nothing against it; otherwise it becomes `suspected_cause` (if some hypothesis has such
  support) or `inconclusive`. `suspected_cause` also needs such support. All text goes through the sanitizer again, and the
  Markdown renderer escapes model text, folds newlines and defangs bare URLs (`https[:]//`, `www[.]`) so
  it cannot form links, images, tables or fake headings.
- **Run status vs. conclusion** are separate: `completed | blocked | failed | budget_exceeded |
  cancelled` versus `supported_cause | suspected_cause | inconclusive | not_evaluated`.

## Pod-restart alerts (stage C2, offline so far)

The input can be an Alertmanager alert instead of a pipeline (`{"alert": {labels, startsAt}}`). Only the
`namespace` and `pod` labels and `startsAt` are used; annotation text is ignored. `startsAt` is the time
limit and cannot be overridden. The alert is in scope only if a configured project has that `namespace`
and the pod name is `<workload>-<replicaset hash>-<suffix>` or `<workload>-<ordinal>` for one of its
`workloads` (the hash alphabet has no vowels, so `orders-api-gateway-0` is not an `orders-api` pod);
otherwise the run is `blocked`. An alert run gets only the pod
tools plus `get_runbook` / `search_past_incidents`; a pipeline run never gets the pod tools.

- `collect` reads `get_pod_status` and `get_pod_events`. The one-call baseline also reads the previous
  logs of every container with a last termination, the rollout history and `memory_vs_limit`.
- Tools only accept the alerted pod and its workload; the namespace always comes from the scope.
  `get_metric` takes a template name (`memory_vs_limit`, `restarts`, `cpu_throttling`), never a query.
- Time cut: events, revisions and a last termination dated after the alert (or undated) are excluded;
  metric points outside the 2 hours before the alert are dropped; previous logs are cut like job logs,
  and excluded when the previous container ended after the alert. Known gaps: pod status fields other
  than `last_state` (phase, node, image, limits, restart count) are values at read time and say so, and
  log lines without a timestamp before the first timestamped line cannot be dated.
- Sources: `FixtureSource` (synthetic cases) and `ClusterSource` (`cluster.py`, live, `investigate
  --alert FILE` with a `[cluster]` config section). `ClusterSource` maps the Kubernetes pod, events
  (`involvedObject.name` = the pod), previous log (`previous=true`, `tailLines`, `timestamps=true` so
  every line is dated for the time cut) and the ReplicaSets owned by the workload's Deployment. Metrics
  are one aggregated series per template from `query_range` (5-minute step, `max_source_resolution=5m`
  so windows older than the raw retention still return downsampled data). Node events (another
  namespace) are not read. Events are matched to this pod's uid, so an earlier pod with the same name
  does not mix in. An event's time is its first occurrence; its count and last time are shown only when
  the last occurrence is before the alert. Only Deployments are supported for rollouts; another owner
  kind is reported as unavailable, not as "no revisions". kubectl output over 20 MB is refused.
  `GitLabSource` and `LiveSource` report the pod calls as unsupported.

## Budget

All limits are in `[budget]` in the config. The defaults are starting values, not tuned operational
values.

| limit | effect |
|---|---|
| `max_tool_calls` | reserved before each tool call; exceeded → `budget_exceeded` |
| `max_model_calls` | the last call is reserved for synthesis; planning stops one call earlier |
| `wall_clock_s` | checked before each call; per-call timeouts never exceed the time left. Planning stops while `min(model_timeout_s, wall_clock_s / 2)` is still left, and planning model calls and tool calls get timeouts that never reach into that reserve, so synthesis has time. If the clock is gone anyway: no synthesis call, `budget_exceeded`, deterministic partial report |
| `source_timeout_s`, `model_timeout_s` | the caller stops waiting; the worker thread is a daemon and its result is ignored |
| `max_evidence_chars`, `max_context_chars` | evidence cut (after redaction) and model view size |
| `max_output_tokens`, `max_decide_tokens` | `max_tokens` for synthesis and planning calls (includes the model's reasoning); the scripted model ignores them |
| `max_cost_usd` | money limit per run (default $1). Before each model call its worst case is reserved — input counted as one token per UTF-8 byte of everything sent (an upper bound for any tokenizer) plus `max_tokens` × output price — and settled afterwards with the cost from that call's own reply. A call whose cost is not reported (timeout, transport error) is charged at the reservation and the report marks the cost as not exact. A planning call runs only while its worst case plus a synthesis call's worst case are still left |
| `max_failed_jobs` | failed job logs fetched up front |

Invalid model output gets one retry (it costs a model call). Planning retries do not extend the budget.
If synthesis still fails (invalid output, model error, timeout before the deadline), the run ends
`failed` with a deterministic partial report and conclusion `not_evaluated`. The LangGraph step limit is
derived from the budget, so a long loop of denied calls ends in `budget_exceeded`, not a crash. An
unexpected error ends `failed`; the report keeps the progress made so far and names only the exception
type and code location (no message, which could hold data). Token use is counted only for calls that
returned.

## Model adapter (stage B)

`openrouter.OpenRouterModel` calls OpenRouter's chat completions endpoint with `httpx` (no retries, no
redirects). Each call sends the versioned system prompt and the model view as JSON, and asks for a
strict JSON-schema answer (`response_format.json_schema`, `strict: true`). The planning schema's
`action` is one of: `finish`, or `check` with exactly one tool and only that tool's arguments, so the
model cannot mix arguments across tools. Over-long text is trimmed to the Pydantic limits instead of
being rejected (strict schemas cannot carry `maxLength`). The workflow still validates every answer with
`Decision` / `ReportDraft`; non-JSON text becomes invalid output that goes through the repair retry.
`finish_reason` other than `stop` (length, content filter, error) is a model error that still reports
its cost. Each call returns a `Reply` carrying its own usage and cost, so a call that finishes after a
timeout cannot change another call's accounting. The HTTP client ignores proxy environment variables
(`trust_env=False`) so the bearer key goes only to OpenRouter, and it is closed after each run. Routing is restricted with `provider: {zdr: true, data_collection: "deny",
require_parameters: true, max_price}`. Reasoning effort comes from `[model]` in the config (default
`medium`).

The one-call **baseline** (`run_investigation(..., mode="baseline")`) collects the same initial context,
adds the commit range of the pipeline and the runbook matching the first error line, and makes a single
synthesis call — no planning loop. (The stage B results from 2026-11-16 used an earlier baseline without
the commit range.)

`investigate` runs the baseline by default since 2026-11-17 (`--workflow agent` for the loop): on every
eval and on a few real alerts the loop gave the same answers at about 4× the cost (`docs/evaluation.md`).
The eval command still runs both.

**Real-data gate:** `investigate --model openrouter` on a live source (not a synthetic `--case`) refuses
to run without `--allow-real-data`, an explicit opt-in that real data may go to the model.
It goes through the same dispatcher, sanitizer and report validation, so the comparison only differs in
the loop.

## Decisions

- Own `StateGraph` + small model protocol instead of a prebuilt ReAct agent: the loop, budget and
  termination are the things this project is meant to teach, so they stay explicit.
- stdlib `argparse`, `sqlite3`, `tomllib`: enough for a single-user CLI.
- The timeout uses a daemon thread rather than killing work: Python cannot kill a thread. A hung source
  stops blocking the run, but its thread lives until the process exits.
- The prompt is shipped inside the package (`src/sre_investigator/prompts/`) so it is in the wheel and
  image; its sha256 prefix is the prompt version in reports and traces.
