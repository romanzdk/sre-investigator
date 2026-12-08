# Contributing

This is a personal, work-in-progress project. Issues with ideas, questions or bugs are welcome.
For a larger change, open an issue first so we can agree on the approach.

## Local checks

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/). These are the same checks CI runs:

```bash
uv sync
uv run mypy
uv run pytest                              # offline; network is blocked in every test
uv run sre-investigator eval --split all   # scripted eval, no model calls
```

## Rules

- Tests and eval cases use **synthetic data only**. Never commit real logs, alerts, hostnames,
  project ids or tokens.
- A new tool must stay read-only and go through the dispatcher (allowlist, scope, budget,
  sanitizer). Add a security test for it in `tests/security/`.
- Do not change ground truth (`evals/ground_truth`) to make a run pass.
