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
  tools, and a time limit (`incident_time`). The time limit cuts changes, past incidents and runbooks
  (undated items are excluded). Pipeline context and failed-job logs are the incident itself and are not
  cut. The model, the alert text, a URL in a log or a ticket comment
  cannot change it. The dispatcher also only accepts the investigated pipeline id.
- **Dispatcher** (`tools.Dispatcher.call`) is the only way the investigation reads data (the eval
  baseline reads fixtures directly, outside the agent). For every call it checks the tool
  allowlist, validates arguments with strict Pydantic models (no extra fields, SHA and plain-text patterns),
  checks project / pipeline / service against the scope, refuses an identical repeat, reserves budget,
  runs the source call with a timeout, sanitizes, truncates and returns an `Evidence` envelope. Denials
  are final and recorded.
- **Sources** (`sources.py`): `FixtureSource` reads one synthetic case file. `LiveSource` raises
  `SourceUnsupported`, which ends the run as `blocked`. There is no fake success.
- **Model** (`llm.Model`): two methods, `decide` and `synthesize`, returning raw dicts. The workflow
  validates them with `Decision` / `ReportDraft`. This mirrors real structured output, where the model
  can return anything. `ScriptedModel` is a test adapter that replays a script.
- **Model view** (`workflow.Ctx.view`): rebuilt each call from the evidence store, not appended chat
  history. Content of the oldest evidence is replaced by a placeholder when `max_context_chars` is hit.
- **Report validation** (`workflow.finalize`): observations and supporting references that point to
  unknown, foreign or non-ok evidence are dropped with a note; unknown contradicting ids are dropped too,
  while non-ok contradicting ids are kept (conservative: they still block `supported_cause`); `supported_cause` needs at least one hypothesis with valid supporting evidence and
  nothing contradicting it, otherwise it is downgraded. All text goes through the sanitizer again.
- **Run status vs. conclusion** are separate: `completed | blocked | failed | budget_exceeded |
  cancelled` versus `supported_cause | suspected_cause | inconclusive | not_evaluated`.

## Budget

All limits are in `[budget]` in the config. The defaults are starting values, not tuned operational
values.

| limit | effect |
|---|---|
| `max_tool_calls` | reserved before each tool call; exceeded → `budget_exceeded` |
| `max_model_calls` | the last call is reserved for synthesis; planning stops one call earlier |
| `wall_clock_s` | checked before each call; per-call timeouts never exceed the time left; when passed, no synthesis call, deterministic partial report |
| `source_timeout_s`, `model_timeout_s` | the caller stops waiting; the worker thread is a daemon and its result is ignored |
| `max_evidence_chars`, `max_context_chars` | evidence cut (after redaction) and model view size |
| `max_output_tokens` | passed to the model; the scripted model ignores it |
| `max_failed_jobs` | failed job logs fetched up front |

Invalid model output gets one retry (it costs a model call). Planning retries do not extend the budget.
If synthesis still fails (invalid output, model error, timeout), the run ends `failed` with a
deterministic partial report and conclusion `not_evaluated`.

## Decisions

- Own `StateGraph` + small model protocol instead of a prebuilt ReAct agent: the loop, budget and
  termination are the things this project is meant to teach, so they stay explicit.
- stdlib `argparse`, `sqlite3`, `tomllib`: enough for a single-user CLI.
- The timeout uses a daemon thread rather than killing work: Python cannot kill a thread. A hung source
  stops blocking the run, but its thread lives until the process exits.
- The prompt is shipped inside the package (`src/sre_investigator/prompts/`) so it is in the wheel and
  image; its sha256 prefix is the prompt version in reports and traces.
