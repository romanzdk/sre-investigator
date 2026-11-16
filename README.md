# sre-investigator

A small CLI that investigates one failed data pipeline. It collects evidence through scoped, read-only
tools, keeps observations apart from hypotheses, cites evidence ids, and says "inconclusive" when the
evidence does not decide it.

It is also a learning project for applied AI engineering: tool design, a bounded agent loop
(LangGraph), structured outputs, evidence handling, evals, tracing and security boundaries.

## Status: stage A offline base verified; stage B model eval run on synthetic data

| What | State |
|---|---|
| Workflow, tools, scope/budget/sanitization policy, SQLite, tracing, CLI | implemented, checked by deterministic tests |
| Docker image | built and smoke-run by hand (`--network none`); no automated test |
| Data | **synthetic fixtures only** (`evals/cases`) |
| Model | default: **scripted test adapter** (`scripted-fake`), not AI. `--model openrouter`: Claude Sonnet 5.5 via OpenRouter (stage B) |
| Real LLM (OpenRouter) | implemented and run on the **synthetic** eval set only; see [evaluation](docs/evaluation.md) for measured results |
| Live GitLab / Jira | not implemented — stage C. `LiveSource` ends every run as `blocked` |
| Diagnostic quality of a real model | measured once on 14 synthetic cases (small set, AI judge + human sheet) — not on real incidents |

This is not a production SRE agent.

## Commands

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --frozen                         # install from the lockfile
uv run pytest                            # all tests, network blocked
uv run ruff check src tests && uv run mypy

# one investigation on a synthetic case (prints Markdown, stores run in var/)
uv run sre-investigator investigate --case evals/cases/c01-schema-change
uv run sre-investigator investigate --case evals/cases/c10-unknown --out reports/

# live mode is not implemented: this ends as blocked (exit code 2)
uv run sre-investigator investigate --project 101 --pipeline 5001 --incident-time 2026-03-10T08:10:00+00:00

uv run sre-investigator runs             # list stored runs
uv run sre-investigator purge            # delete runs + trace lines older than retention_days
uv run sre-investigator eval            # run the synthetic dev eval set (--split holdout|all)

# stage B: real model (Claude Sonnet 5.5 via OpenRouter) on the synthetic cases
export OPENROUTER_API_KEY=...            # from a secret store; never put it in a file in the repo
uv run sre-investigator investigate --model openrouter --case evals/cases/c01-schema-change
uv run sre-investigator eval --model openrouter --judge --baseline --max-total-cost 3.5 --out reports/dev.json

# container (local build only, no network needed at runtime)
docker build -t sre-investigator:dev .
docker run --rm --network none sre-investigator:dev investigate --case evals/cases/c01-schema-change
docker run --rm --network none sre-investigator:dev eval
```

Exit codes for `investigate`: `0` completed, `1` failed, `2` blocked, `3` budget exceeded, `130`
cancelled (Ctrl-C or SIGTERM), `64` usage error (bad flags, bad config or case file, unwritable `--out`).
A completed run can still conclude `inconclusive`. `eval` exits `1` if any case fails.

Configuration: `config.example.toml` (or `--config`, or `SRE_INVESTIGATOR_CONFIG`). Scope — which projects,
services and tools an investigation may use — comes only from this file.

## Layout

```text
src/sre_investigator/
  cli.py           argparse CLI
  config.py        settings, budget limits, allowed tools
  models.py        input, scope, evidence, decision, report models
  workflow.py      LangGraph workflow and report validation
  tools.py         domain tools + dispatcher (allowlist, scope, budget, timeout, sanitization)
  policy.py        budget and timeouts
  sanitization.py  redaction, pseudonyms, forbidden data, URL origin checks
  sources.py       fixture source, live stub, runbook store
  llm.py           model interface + scripted test model
  prompts/         versioned system prompt (for stage B)
  storage.py       SQLite store
  tracing.py       metadata-only trace sink
  rendering.py     Markdown / JSON report
  evaluation.py    eval runner + non-agent baseline
runbooks/          SYNTHETIC runbooks
evals/cases/       SYNTHETIC agent-visible fixtures
evals/fake_scripts scripted test-model replays
evals/ground_truth expected results, read only by the eval runner
docs/              architecture, security, data policy, evaluation
```

Read next: [architecture](docs/architecture.md), [security](docs/security.md),
[data policy](docs/data-policy.md), [evaluation](docs/evaluation.md).
