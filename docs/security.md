# Security

Untrusted content (logs, runbooks, tickets, commit titles) is always data. The prompt says so, but the
real limits are enforced in code, outside the model.

## Threats and controls

| Threat | Control | Test |
|---|---|---|
| Prompt injection in a log or old ticket | model can only request allowlisted tools; scope is from config; denials are final | `test_model_cannot_widen_scope`, eval `c11-prompt-injection` |
| Scope widening to another project, pipeline or service | dispatcher checks every argument against the frozen scope; job → pipeline → project relation is verified | `test_denied_calls` |
| Generic tool abuse (shell, SQL, URL fetch, JQL) | no such tools exist; extra arguments are rejected; query text is `[\w .-]{1,100}` | `test_denied_calls` |
| Credential / content exfiltration | sanitizer before model view, SQLite, trace and on the final report; ref URLs drop userinfo and secret params | `tests/security/test_sanitization.py`, `test_canaries_never_leave_the_sanitizer`, eval `c12` |
| SSRF / redirects | stage A makes no HTTP calls. `check_origin` / `check_redirect` exist for the future live adapter: https only, exact allowed origin, no userinfo, no cross-origin redirect. Evidence URLs are references, never fetch targets | `test_check_origin_refuses_other_origins` |
| Path traversal in runbooks / fixtures | runbooks: flat directory, resolved path must stay in the root, escaping symlinks ignored; fixtures: case directory fixed at start, model never passes paths | `tests/security/test_runbook_paths.py` |
| Unbounded loops / cost | tool, model, wall-clock, timeout, size limits; repeat denial; synthesis reserved | `tests/unit/test_budget.py`, budget tests in `test_workflow.py`, eval `c14` |
| Leaks via logs, traces, errors, reports | trace keys are an allowlist of scalars; errors are recorded by exception type only; report text sanitized again | `test_trace_accepts_only_metadata_keys`, `test_unexpected_error_is_saved_as_failed` |
| Fake or unrelated evidence | ids are per-run; unknown / foreign / unavailable ids are dropped and the conclusion downgraded | `test_foreign_or_unknown_evidence_ids_are_dropped` |
| Later information (postmortem, hotfix, newer runbook) | items dated after `incident_time` are excluded; undated items are excluded | eval `c15-future-info`, `test_items_after_incident_time_are_excluded` |
| Remote mutation | sources expose read methods only; the dispatcher has no write path | `test_source_is_never_asked_to_mutate` |
| Hidden SDK telemetry | LangGraph pulls in `langsmith`; the graph runs inside `tracing_context(enabled=False)`, and worker threads copy that context, so `LANGSMITH_TRACING=true` in the shell has no effect. The image also sets both tracing env vars to `false` | `test_langsmith_tracing_stays_off_even_if_env_enables_it` |
| Network in tests | `socket.connect`, `create_connection`, `getaddrinfo` raise in every test | `test_network_is_blocked_in_tests` |

## Limits (honest)

- Pattern matching is not DLP. A secret with no known prefix and no key name next to it is not caught
  (asserted in `test_documented_limit_bare_high_entropy_string_is_not_detected`).
- The payment-card check (Luhn, 15–16 digits starting 3–6) can withhold a log that contains a long
  numeric id by chance. That fails closed on purpose.
- A mocked read-only source does not prove a real GitLab/Jira token is read-only. Before stage C the real
  token's permissions must be tested.
- The sanitizer key for pseudonyms is random per run: pseudonyms are consistent inside one
  investigation and not linkable across runs. A hash or pseudonym is not anonymization.
- V1 is a single-user CLI. Before team use: authentication and access control for stored reports, and a
  separate, fixed-target Slack writer (renderer only in v1, nothing is sent).
