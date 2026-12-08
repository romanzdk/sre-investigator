<div align="center">

# sre-investigator

**An evidence-first LLM investigator for failed CI pipelines and pod restarts.**<br>
Every claim cites its evidence. When the evidence does not decide it, the report says *inconclusive*.

[![CI](https://github.com/romanzdk/sre-investigator/actions/workflows/ci.yml/badge.svg)](https://github.com/romanzdk/sre-investigator/actions/workflows/ci.yml)
![Python 3.13](https://img.shields.io/badge/python-3.13-blue)
![Status: work in progress](https://img.shields.io/badge/status-work%20in%20progress-orange)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Key finding](#key-finding) · [Example](#example) · [Quick start](#quick-start) · [Status](#status) · [How it works](#how-it-works) · [Docs](docs/architecture.md)

</div>

Give it a failed pipeline or a pod-restart alert and it
gathers evidence through a few scoped, read-only tools, keeps observations apart from hypotheses, cites
an evidence id for every claim, and says *inconclusive* when the evidence does not decide it.

It is a small, honest learning project in applied AI engineering. The interesting parts are not the
model call but everything around it:

- **A bounded agent loop** (LangGraph) with explicit state, termination and budgets: tool calls, model
  calls, wall clock, timeouts, context size and money — each reserved *before* the call.
- **Tools the model cannot misuse:** an allowlist, scope fixed by config (not by the alert or the
  model), strict argument schemas, job → pipeline → project checks, no repeats, denials are final.
- **Data hygiene at every boundary:** secrets redacted, emails and ids pseudonymised, forbidden data
  withheld line by line before anything reaches the model, SQLite or the trace; traces hold metadata
  only; nothing dated after the incident is shown.
- **Claims checked against evidence:** unknown or foreign evidence ids are dropped; a *supported* cause
  needs exactly one explanation backed by a job log or a commit, with nothing against it.
- **An eval harness** with 15 synthetic pipeline cases and 10 pod-restart alert cases (prompt injection, canary secrets, misleading deploys,
  missing logs, later information…), ground truth the agent cannot read, a one-call baseline, an AI
  judge and a sheet for human review.

> **Status: work in progress.** Stage A (offline vertical slice) is verified by deterministic tests that run offline in CI. Stage B ran Claude
> Sonnet 5.5 via OpenRouter on the synthetic cases only. Stage C reads a live GitLab. Pod-restart alerts
> (stage C2) ran on the synthetic cases and on a few real alerts (read-only cluster access, details private); Jira is not connected.
> This is not a production SRE agent. See [Status](#status).

## Key finding

On every eval split, and on a few real alerts, the agent loop gave the same answers as a single
model call over a fixed set of evidence, at about 4–5× the cost and 4× the time. So `investigate`
now runs the one-call baseline by default, and the loop stays available with `--workflow agent`.
Details and limits in [evaluation](docs/evaluation.md).

## Example

A real-model run on a synthetic case (abridged):

```text
> Mode: source=fixtures, model=openrouter:anthropic/claude-sonnet-5.5
- Run status: completed
- Conclusion: suspected_cause

## Hypotheses (not proven)
- Commit bbbbbbb removed discount_code from the orders_v view, and load_orders queries that view,
  so the query fails with UndefinedColumn.
  - for: ev-…-02 (job log), ev-…-03 (changes)
- The failing statement references discount_code on a different object and the view change is a
  coincidence in timing.
  - for: none   - against: ev-…-03

## Run metrics
- tool calls: 3, model calls: 3, wall time: 19567 ms
- tokens in/out: 9025/2285, cost: 0.0409
```

## Quick start

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --frozen
uv run pytest                                          # offline, network blocked in every test
uv run sre-investigator investigate --case evals/cases/c01-schema-change
uv run sre-investigator eval                           # scripted eval: a software test, no model calls
uv run sre-investigator eval --root evals/alerts       # same for the pod-restart alert cases
```

The default model is a **scripted test adapter** that replays a fixed script — it tests the software,
not AI quality. To use a real model:

```bash
export OPENROUTER_API_KEY=...          # from a secret store; never put it in a file in the repo
uv run sre-investigator investigate --model openrouter --case evals/cases/c01-schema-change
uv run sre-investigator eval --model openrouter --judge --baseline --max-total-cost 3.5 --out reports/dev.json
```

## Commands

```bash
uv run sre-investigator investigate --case DIR [--model scripted|openrouter] [--out DIR]
uv run sre-investigator --config LIVE.toml investigate --project N --pipeline N --incident-time ISO \
    [--model openrouter --allow-real-data]       # live GitLab; GITLAB_TOKEN from the environment
uv run sre-investigator --config LIVE.toml investigate --alert ALERT.json \
    [--model openrouter --allow-real-data]       # live pod-restart alert; needs [cluster]
uv run sre-investigator runs                    # list stored runs
uv run sre-investigator purge [--older-than-days N]
# investigate runs the one-call baseline by default; --workflow agent runs the tool loop
uv run sre-investigator eval [--split dev|holdout|all] [--model openrouter] [--judge] [--baseline]
                             [--repeat N] [--max-total-cost USD] [--out FILE]

docker build -t sre-investigator:dev .          # local build; the image is never pushed
docker run --rm --network none sre-investigator:dev investigate --case evals/cases/c01-schema-change
# the image is meant for offline smoke runs; runs are stored in /app/var inside the container and
# are lost on exit unless you mount a volume there (owned by uid 10001)
```

Exit codes for `investigate`: `0` completed, `1` failed, `2` blocked, `3` budget exceeded, `130`
cancelled (Ctrl-C or SIGTERM), `64` usage error. A completed run can still conclude `inconclusive`.
`eval` exits `1` if any case fails.

Configuration lives in `config.example.toml` (or `--config`, or `SRE_INVESTIGATOR_CONFIG`). Scope —
which projects, services and tools an investigation may use — comes only from this file.

## Status

| What | State |
|---|---|
| Workflow, tools, scope / budget / sanitization policy, SQLite, tracing, CLI | implemented, checked by deterministic tests (CI) |
| Docker image | built and smoke-run offline in CI; never pushed |
| Data in this repo | **synthetic fixtures only** (`evals/cases`, `evals/alerts`); real-data runs stay private |
| Real model (Claude Sonnet 5.5 via OpenRouter) | implemented and run on the synthetic eval set; results in [evaluation](docs/evaluation.md) |
| Live GitLab | read-only source implemented (stage C); tried on a few real failed pipelines (details private) |
| Pod-restart alerts | workflow, tools, 10 synthetic cases (`evals/alerts`) and a read-only live source (`--alert`, kubectl `get --raw` + Prometheus); model eval and a small real-data trial done; the agent loop was not better than one call, so `investigate` defaults to the baseline |
| Jira (past incidents) | not connected; the tool reports it as unsupported |
| Diagnostic quality on real incidents | **not measured** |

## How it works

### Components

```mermaid
flowchart LR
    CLI["CLI<br/>investigate / eval"] --> CFG["Config<br/>projects, scope, budget"]
    CLI --> WF["Workflow<br/>LangGraph state graph"]
    WF --> D["Dispatcher<br/>allowlist, scope, time cut,<br/>budget, sanitizer"]
    WF --> M["Model adapter"]
    WF --> ST[("SQLite store<br/>runs, evidence, reports")]
    WF --> TR[("JSONL trace")]
    D --> FX["FixtureSource<br/>synthetic cases"]
    D --> GL["GitLabSource<br/>GET only"]
    D --> CL["ClusterSource"]
    D --> RB["Runbooks<br/>local files"]
    CL --> K8S["kubectl get --raw<br/>fixed paths"]
    CL --> PROM["Prometheus / Thanos<br/>GET, fixed queries"]
    M --> SM["ScriptedModel<br/>tests"]
    M --> OR["OpenRouter<br/>ZDR, structured output"]
```

### Workflow

`investigate` runs the **baseline** by default: one model call over a fixed set of evidence.
`--workflow agent` runs the tool loop instead.

```mermaid
flowchart TD
    S([start]) --> V["validate<br/>scope from config only"]
    V -- "outside config" --> F
    V --> C["collect<br/>pipeline: context + failed job logs<br/>alert: pod status + events"]
    C -- "baseline: + fixed extra evidence" --> SY
    C -- agent --> R["reason<br/>model picks: check or finish"]
    R -- "check tool + args" --> K["check<br/>Dispatcher runs one tool"]
    K --> R
    R -- "finish / budget / error" --> SY["synthesize<br/>one reserved model call"]
    SY --> F["finalize<br/>check evidence ids, downgrade<br/>unsupported causes, store"]
    F --> E([report])
```

### One tool call (agent mode)

```mermaid
sequenceDiagram
    participant W as Workflow
    participant M as Model (OpenRouter)
    participant D as Dispatcher
    participant S as Source
    W->>M: decide(task, scope, evidence so far)
    M-->>W: {"kind": "check", "tool": "get_previous_logs", "args": {...}}
    W->>D: call(tool, args)
    D->>D: allowlist, strict args, scope (pod/project), repeat check, budget
    D->>S: read (timeout)
    S-->>D: raw data
    D->>D: cut after incident time, sanitize, truncate
    D-->>W: Evidence (id, status, content)
    W->>M: decide(... + new evidence)
    M-->>W: {"kind": "finish"}
    W->>M: synthesize(all evidence)
    M-->>W: report draft
    W->>W: validate claims against evidence ids
```

### Data flow and trust

```mermaid
flowchart TB
    subgraph Inputs["Untrusted input"]
        A["Alert / pipeline id"]
        L["Logs, events, commits"]
    end
    subgraph Local["Local process"]
        SC["Scope<br/>from config, not from input"]
        SAN["Sanitizer<br/>secrets redacted, names pseudonymized"]
        EV["Evidence envelopes"]
        RP["Report + validation"]
    end
    A --> SC
    L --> SAN --> EV
    SC --> EV
    EV -- "sanitized evidence only<br/>needs --allow-real-data for live data" --> LLM["OpenRouter model"]
    LLM -- "JSON, checked against schema<br/>and evidence ids" --> RP
    RP --> OUT["Markdown / JSON report<br/>SQLite store"]
```

The model never gets credentials, never writes queries, paths or URLs, and cannot widen the scope.
Every source is read-only: GitLab GET, `kubectl get --raw` on fixed paths, Prometheus GET.

Details: [architecture](docs/architecture.md) · [call trace](docs/call-trace.md) · [security](docs/security.md) ·
[data policy](docs/data-policy.md) · [evaluation](docs/evaluation.md).

## Layout

```text
src/sre_investigator/
  cli.py           argparse CLI
  config.py        settings, budget limits, model config, allowed tools
  models.py        input, scope, evidence, decision, report models
  workflow.py      LangGraph workflow, budgets and report validation
  tools.py         domain tools + dispatcher (allowlist, scope, budget, timeout, sanitization)
  policy.py        budget, cost reservation and timeouts
  sanitization.py  redaction, pseudonyms, forbidden data, URL origin checks
  sources.py       fixture source, live stub, runbook store
  gitlab.py        read-only live GitLab source (stage C)
  cluster.py       read-only Kubernetes (kubectl get --raw) + Prometheus source (stage C2)
  llm.py           model interface + scripted test model
  openrouter.py    OpenRouter adapter (strict JSON schema, privacy routing)
  prompts/         versioned system and judge prompts
  storage.py       SQLite store
  tracing.py       metadata-only trace sink
  rendering.py     Markdown / JSON report
  evaluation.py    eval runner, judge, baselines, review sheet
runbooks/          SYNTHETIC runbooks
evals/cases/       SYNTHETIC agent-visible fixtures
evals/fake_scripts scripted test-model replays
evals/ground_truth expected results, read only by the eval runner
docs/              architecture, security, data policy, evaluation
```

## Contributing and security

Issues and ideas are welcome, see [CONTRIBUTING](CONTRIBUTING.md). Please report security problems
privately, see [SECURITY](SECURITY.md).

## License

[MIT](LICENSE)
