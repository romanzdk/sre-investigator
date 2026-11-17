# Call trace of one investigation

What a debugger would step through for

```bash
uv run sre-investigator --config LIVE.toml investigate --project N --pipeline N --incident-time ISO \
    --model openrouter --allow-real-data
```

Recorded with `sys.setprofile` + `threading.setprofile` on a real run of
`investigate --case evals/cases/c01-schema-change` (commit `e1f04c4`), then mapped to the live
GitLab / OpenRouter classes where the run used fixtures and the scripted model. Each entry is
`callee` ← `call site`. Small helpers (budget clock reads, `_iso`, trace `_check`) are left out.
Line numbers drift as the code changes.

## Overview

```mermaid
sequenceDiagram
    autonumber
    participant CLI as cli.py
    participant RI as workflow.py<br/>run_investigation
    participant G as LangGraph nodes<br/>workflow.py
    participant D as tools.py<br/>Dispatcher
    participant S as gitlab.py<br/>GitLabSource
    participant SAN as sanitization.py<br/>Sanitizer
    participant M as openrouter.py<br/>OpenRouterModel
    participant DB as storage.py<br/>Store

    CLI->>CLI: main :310 → _investigate :116
    CLI->>CLI: load_settings, _live_source :256, _openrouter :293, Store
    CLI->>RI: run_investigation :682 (cli :165)
    RI->>G: graph.stream :701
    G->>G: validate :283 → build_scope (models :103)
    G->>DB: Ctx.start :126 → start_run
    G->>D: collect :294 → Ctx.call_tool :155 → Dispatcher.call :272
    D->>D: _validate :236, reserve_tool (policy :45)
    D->>S: run_with_timeout (policy :102) → _fetch :351 → pipeline :106
    S-->>D: dict
    D->>SAN: _record :299 → clean :152
    D-->>G: Evidence
    G->>DB: add_evidence
    Note over G,D: same for job logs, get_changes, get_runbook (baseline)
    alt --workflow agent
        G->>M: reason :375 → ask_model :216 → decide :146
        M-->>G: Decision
        G->>D: check :412 → call_tool
    end
    G->>M: synthesize :422 → ask_model :216 → synthesize :152 → complete_json :158
    M-->>G: ReportDraft
    RI->>RI: finalize :610 → _validated :545, _clean_text :582
    RI->>DB: finish_run
    RI-->>CLI: Report
    CLI->>CLI: render_markdown, print, exit code
```

## Step by step

### 1. Entry and setup — `cli.py`

- [`main`](../src/sre_investigator/cli.py#L310) — console script `sre-investigator` (`pyproject.toml`)
  - [`_parser`](../src/sre_investigator/cli.py#L55) ← cli.py:311
  - [`install_signal_handlers`](../src/sre_investigator/cli.py#L51) ← cli.py:312 (SIGTERM → KeyboardInterrupt)
  - [`_investigate`](../src/sre_investigator/cli.py#L116) ← cli.py:315
    - [`load_settings`](../src/sre_investigator/config.py#L83) ← cli.py:117
    - `--project` branch: usage checks (`--pipeline`, `--incident-time`, `--allow-real-data`) at cli.py:140–150,
      then `InvestigationInput(...)` → validators
      [`_alert_time`](../src/sre_investigator/models.py#L68),
      [`_one_target`](../src/sre_investigator/models.py#L77)
    - [`_live_source`](../src/sre_investigator/cli.py#L256) → [`GitLabSource.__init__`](../src/sre_investigator/gitlab.py#L37)
      (token from `GITLAB_TOKEN` via [`_take_secret`](../src/sre_investigator/cli.py#L251))
      — with `--case` it is [`FixtureSource`](../src/sre_investigator/sources.py#L77) ← cli.py:126
    - [`_openrouter`](../src/sre_investigator/cli.py#L293) → [`OpenRouterModel.__init__`](../src/sre_investigator/openrouter.py#L108)
      — scripted: [`ScriptedModel`](../src/sre_investigator/llm.py#L71) ← cli.py:158
    - [`Store.__init__`](../src/sre_investigator/storage.py#L71) ← cli.py:163 → [`_migrate`](../src/sre_investigator/storage.py#L85)
    - [`JsonlTraceSink`](../src/sre_investigator/tracing.py#L60) ← cli.py:171
    - [`run_investigation`](../src/sre_investigator/workflow.py#L682) ← cli.py:165 → step 2
    - [`render_markdown`](../src/sre_investigator/rendering.py#L30) ← cli.py:174, `print`, return `EXIT_CODES[...]`

### 2. Graph setup — `workflow.py`

- [`run_investigation`](../src/sre_investigator/workflow.py#L682)
  - [`Ctx.__init__`](../src/sre_investigator/workflow.py#L87) ← workflow.py:694
    - [`Budget.__init__`](../src/sre_investigator/policy.py#L21), [`Sanitizer.__init__`](../src/sre_investigator/sanitization.py#L142), [`prompt_version`](../src/sre_investigator/llm.py#L47)
  - [`build_graph`](../src/sre_investigator/workflow.py#L282) ← workflow.py:695 (nodes: validate, collect, reason, check, synthesize, finalize)
  - `graph.stream(...)` ← workflow.py:701 — LangGraph calls each node, then
    [`route`](../src/sre_investigator/workflow.py#L458) reads `state.next` to pick the next one
  - [`finalize`](../src/sre_investigator/workflow.py#L610) ← workflow.py:717 → step 7

### 3. Node `validate`

- [`validate`](../src/sre_investigator/workflow.py#L283)
  - [`build_scope`](../src/sre_investigator/models.py#L103) ← workflow.py:285 → [`Settings.project`](../src/sre_investigator/config.py#L79)
    (project not in config → `ScopeError` → `BLOCKED`, jump to finalize)
  - [`Ctx.start`](../src/sre_investigator/workflow.py#L126) ← workflow.py:291
    - [`Store.start_run`](../src/sre_investigator/storage.py#L109) ← workflow.py:127
    - [`Dispatcher.__init__`](../src/sre_investigator/tools.py#L204) ← workflow.py:129
    - [`RunbookStore.__init__`](../src/sre_investigator/sources.py#L181) ← workflow.py:132
    - [`JsonlTraceSink.emit`](../src/sre_investigator/tracing.py#L65) ← workflow.py:139 (`run_started`)

### 4. Node `collect` (initial evidence)

- [`collect`](../src/sre_investigator/workflow.py#L294)
  - `Ctx.call_tool("get_pipeline_context")` ← workflow.py:299 → **one tool call, step 5**
  - for each failed job: `Ctx.call_tool("get_job_log_excerpt")` ← workflow.py:321
  - baseline only:
    - `Ctx.call_tool("get_changes")` ← workflow.py:331
    - [`_first_error_symptom`](../src/sre_investigator/workflow.py#L489) ← workflow.py:335
    - `Ctx.call_tool("get_runbook")` ← workflow.py:338
    - returns `next = "synthesize"`
  - agent: returns `next = "reason"`

### 5. One tool call

- [`Ctx.call_tool`](../src/sre_investigator/workflow.py#L155)
  - [`Dispatcher.call`](../src/sre_investigator/tools.py#L272) ← workflow.py:157
    - [`_validate`](../src/sre_investigator/tools.py#L236) ← tools.py:273 — allowlist, strict args, project / pipeline / service scope,
      commit range must be the pipeline's own (fails → [`_deny`](../src/sre_investigator/tools.py#L229) → `ToolDenied`)
    - repeat check (`self._seen`) ← tools.py:275
    - [`Budget.reserve_tool`](../src/sre_investigator/policy.py#L45) ← tools.py:277
    - [`Budget.planning_timeout_for`](../src/sre_investigator/policy.py#L87) ← tools.py:285
    - [`run_with_timeout`](../src/sre_investigator/policy.py#L102) ← tools.py:284 — **new daemon thread**
      - `target` ([policy.py:109](../src/sre_investigator/policy.py#L109)) → [`Dispatcher._fetch`](../src/sre_investigator/tools.py#L351) ← tools.py:285
        - `get_pipeline_context`:
          - [`GitLabSource.pipeline`](../src/sre_investigator/gitlab.py#L106) ← tools.py:355
            → [`_object`](../src/sre_investigator/gitlab.py#L91) / [`_pages`](../src/sre_investigator/gitlab.py#L95)
            → [`_get`](../src/sre_investigator/gitlab.py#L74) (`httpx GET`) → [`_check`](../src/sre_investigator/gitlab.py#L65), [`_json`](../src/sre_investigator/gitlab.py#L82)
          - [`_after_incident`](../src/sre_investigator/tools.py#L348) ← tools.py:362 → [`finished_before`](../src/sre_investigator/tools.py#L169) (drops jobs that ended after the incident)
          - [`safe_reference_url`](../src/sre_investigator/sanitization.py#L221) ← tools.py:387
        - `get_job_log_excerpt`:
          - [`GitLabSource.job`](../src/sre_investigator/gitlab.py#L154) ← tools.py:392, `_after_incident` ← tools.py:396
          - [`GitLabSource.job_log`](../src/sre_investigator/gitlab.py#L164) ← tools.py:398 → [`clean_trace`](../src/sre_investigator/gitlab.py#L23)
          - [`Dispatcher._log`](../src/sre_investigator/tools.py#L495) ← tools.py:398
            - [`cut_log_after`](../src/sre_investigator/tools.py#L147) ← tools.py:496 (lines after the incident time)
            - [`Sanitizer.clean`](../src/sre_investigator/sanitization.py#L152) ← tools.py:497
            - [`log_excerpt`](../src/sre_investigator/tools.py#L187) ← tools.py:500 (error lines with context + tail)
        - `get_changes`: [`GitLabSource.changes`](../src/sre_investigator/gitlab.py#L198) ← tools.py:400
        - `get_runbook`: [`RunbookStore.find`](../src/sre_investigator/sources.py#L192) ← tools.py:435
      - main thread waits in `worker.join(timeout)`; on timeout → `EvidenceStatus.TIMEOUT`
    - [`Ctx._on_tool_call`](../src/sre_investigator/workflow.py#L150) ← tools.py:296
      → [`Store.add_tool_call`](../src/sre_investigator/storage.py#L150), `trace.emit("tool_call")`
    - [`Dispatcher._record`](../src/sre_investigator/tools.py#L299) ← tools.py:297
      - [`Sanitizer.clean`](../src/sre_investigator/sanitization.py#L152) ← tools.py:306
        - [`strip_control`](../src/sre_investigator/sanitization.py#L97) ← sanitization.py:162
        - per line [`_forbidden_reason`](../src/sre_investigator/sanitization.py#L175) ← sanitization.py:166 → [`_looks_like_card`](../src/sre_investigator/sanitization.py#L125)
        - [`_redact`](../src/sre_investigator/sanitization.py#L183) ← sanitization.py:170 → [`_redact_pem`](../src/sre_investigator/sanitization.py#L46), regex `sub` (secrets, emails, pseudonyms)
      - [`keep_head_and_tail`](../src/sre_investigator/tools.py#L178) if over `max_evidence_chars`
      - builds `Evidence(evidence_id="ev-<run>-NN", ...)`
  - [`Store.add_evidence`](../src/sre_investigator/storage.py#L127) ← workflow.py:158

### 6. Model calls

Agent only — the loop `reason ⇄ check`:

- [`reason`](../src/sre_investigator/workflow.py#L375)
  - [`Ctx.ask_model("decide")`](../src/sre_investigator/workflow.py#L216) — see below
  - `Decision.model_validate` ← workflow.py:390 → [`_tool_for_check`](../src/sre_investigator/models.py#L203)
    (invalid → retry with feedback, up to `MAX_REPAIRS`)
  - `kind == "finish"` → synthesize; `kind == "check"` → check
- [`check`](../src/sre_investigator/workflow.py#L412) → `Ctx.call_tool(pending.tool, pending.args)` → step 5 → back to reason

Both modes:

- [`synthesize`](../src/sre_investigator/workflow.py#L422)
  - [`Ctx.ask_model("synthesize")`](../src/sre_investigator/workflow.py#L216) ← workflow.py:428
  - `ReportDraft.model_validate` ← workflow.py:429

Inside one model call:

- [`Ctx.ask_model`](../src/sre_investigator/workflow.py#L216)
  - [`Ctx.view`](../src/sre_investigator/workflow.py#L169) ← workflow.py:218 — `ModelView`: task, scope, allowed tools, evidence
    (largest non-initial evidence replaced by `OMITTED` over `max_context_chars`), budget snapshot
  - [`OpenRouterModel.worst_case_cost`](../src/sre_investigator/openrouter.py#L139) ← workflow.py:220
  - `Budget.reserve_cost`, [`Budget.reserve_model`](../src/sre_investigator/policy.py#L53) ← workflow.py:228
  - [`run_with_timeout`](../src/sre_investigator/policy.py#L102) ← workflow.py:239 — **new daemon thread**
    - [`OpenRouterModel.decide`](../src/sre_investigator/openrouter.py#L146) → [`decision_schema`](../src/sre_investigator/openrouter.py#L45) via [`_view_schema`](../src/sre_investigator/openrouter.py#L85)
      or [`OpenRouterModel.synthesize`](../src/sre_investigator/openrouter.py#L152) with `REPORT_SCHEMA`
      - [`load_prompt`](../src/sre_investigator/llm.py#L43)
      - [`complete_json`](../src/sre_investigator/openrouter.py#L158) → `httpx POST` ← openrouter.py:180
        (strict `json_schema`, `provider.zdr = true`, `data_collection = "deny"`)
      - [`_trim`](../src/sre_investigator/openrouter.py#L96) (and [`_decision`](../src/sre_investigator/openrouter.py#L89) for decide)
  - `finally`: `Budget.settle_cost`, `trace.emit("model_call")` ← workflow.py:262

### 7. `finalize`

- [`finalize`](../src/sre_investigator/workflow.py#L610) ← workflow.py:717
  - [`_validated`](../src/sre_investigator/workflow.py#L545) ← workflow.py:617
    - [`_check_refs`](../src/sre_investigator/workflow.py#L526) — drops unknown / not-OK evidence ids
    - [`_known_refs`](../src/sre_investigator/workflow.py#L538)
    - downgrades `supported_cause` unless exactly one hypothesis is backed by log, change or pod evidence and not contradicted
  - [`_clean_text`](../src/sre_investigator/workflow.py#L582) ← workflow.py:627 — recursive `Sanitizer.clean` over the model's text
  - [`_limitations`](../src/sre_investigator/workflow.py#L598) ← workflow.py:653
  - `Report(...)` with `Metrics`
  - [`render_json`](../src/sre_investigator/rendering.py#L18) ← workflow.py:664, [`render_markdown`](../src/sre_investigator/rendering.py#L30) ← workflow.py:665
  - [`Store.finish_run`](../src/sre_investigator/storage.py#L157) ← workflow.py:659
  - `trace.emit("run_finished")` ← workflow.py:668
- back in `_investigate`: `Store.close`, `model.close`, `GitLabSource.close` (ExitStack), print, exit code

## Breakpoints worth setting

| To see | Break at |
|---|---|
| which project/pipeline is in scope | `build_scope` — models.py:103 |
| every tool call and denial | `Dispatcher.call` — tools.py:272 |
| raw GitLab data before cleaning | `Dispatcher._fetch` — tools.py:351 |
| what is redacted | `Sanitizer.clean` — sanitization.py:152 |
| exactly what the model gets | `Ctx.view` return — workflow.py:169 |
| the HTTP body sent to OpenRouter | `complete_json` — openrouter.py:180 |
| the agent's choice | `reason` after `Decision.model_validate` — workflow.py:390 |
| why a cause was downgraded | `_validated` — workflow.py:545 |

Tool and model calls run in a worker thread (`run_with_timeout`), so a breakpoint inside `_fetch` or
`complete_json` stops that thread, not the main one. Raise `source_timeout_s`, `model_timeout_s` and `wall_clock_s` in the config while debugging,
or the main thread reports a timeout.
