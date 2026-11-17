# Security

Untrusted content (logs, runbooks, tickets, commit titles) is always data. The prompt says so, but the
real limits are enforced in code, outside the model.

## Threats and controls

| Threat | Control | Test |
|---|---|---|
| Prompt injection in a log or old ticket | model can only request allowlisted tools; scope is from config; denials are final | `test_model_cannot_widen_scope`, eval `c11-prompt-injection` |
| Scope widening to another project, pipeline or service | dispatcher checks every argument against the frozen scope; job → pipeline → project relation is verified | `test_denied_calls` |
| Generic tool abuse (shell, SQL, URL fetch, JQL) | no such tools exist; extra arguments are rejected; query text is `[\w .-]{1,100}` | `test_denied_calls` |
| Credential / content exfiltration | sanitizer before model view, SQLite, trace and on the final report (known token prefixes incl. GitLab, GitHub, Slack, AWS, OpenRouter, Anthropic; auth and cookie headers; key=value secrets; URL credentials; PEM keys; JWTs); reference URLs keep no userinfo and no query string; source refs are sanitized; Markdown output escapes model text, folds newlines and defangs bare URLs so it cannot create links, images or headings that leak data or mislead when rendered | `tests/security/test_sanitization.py`, `test_canaries_never_leave_the_sanitizer`, eval `c12` |
| SSRF / redirects | stage A makes no HTTP calls. `check_origin` / `check_redirect` exist for the future live adapter: https only, exact allowed origin, no userinfo, no cross-origin redirect. Evidence URLs are references, never fetch targets | `test_check_origin_refuses_other_origins`, `test_cross_origin_redirect_is_refused` |
| Path traversal in runbooks / fixtures | runbooks: flat directory, resolved path must stay in the root, escaping symlinks ignored; fixtures: case directory fixed at start, model never passes paths | `tests/security/test_runbook_paths.py` |
| Unbounded loops / cost | tool, model, wall-clock, timeout, size limits; repeat denial; synthesis reserved | `tests/unit/test_budget.py`, budget tests in `test_workflow.py`, eval `c14` |
| Leaks via logs, traces, errors, reports | trace keys are an allowlist of scalars; errors are recorded by exception type only; report text sanitized again | `test_trace_accepts_only_metadata_keys`, `test_unexpected_error_is_saved_as_failed` |
| Fake or unrelated evidence | ids are per-run; unknown / foreign / unavailable ids are dropped and the conclusion downgraded | `test_foreign_or_unknown_evidence_ids_are_dropped` |
| Later information (postmortem, hotfix, newer runbook, later log lines) | jobs finished later or with no zoned finish time, later log lines and their untimestamped continuation lines, later or undated changes and incidents, runbooks with no date or dated on/after the incident day are excluded | eval `c15-future-info`, `test_items_after_incident_time_are_excluded`, `test_jobs_finished_after_incident_are_excluded`, `test_job_without_finish_time_is_excluded`, `test_log_lines_after_incident_are_cut`, `test_untimestamped_lines_after_a_late_line_are_cut`, `test_runbook_from_incident_day_is_excluded`, `test_undated_runbook_is_excluded` |
| Regex denial of service (CPU-bound regex holds the GIL, so thread timeouts cannot stop it) | sanitizer keeps only the first and last 100 000 characters and all patterns use bounded repeats (private-key blocks are removed by a linear line scan, terminated or not) | `test_long_runs_are_sanitized_quickly`, `test_oversized_input_keeps_the_tail`, `test_unterminated_private_key_markers_are_fast` |
| Model text reaching traces | an unknown tool name is recorded as `unknown`; invalid-argument messages name only known fields | `test_model_chosen_tool_name_is_not_recorded`, `test_extra_argument_names_are_not_echoed` |
| Remote mutation | structural: the `Source` protocol has read methods only and the dispatcher has no write path | `test_source_is_never_asked_to_mutate` (a smoke check of which methods are touched) |
| Hidden SDK telemetry | LangGraph pulls in `langsmith`; the graph runs inside `tracing_context(enabled=False)`, and worker threads copy that context, so `LANGSMITH_TRACING=true` in the shell has no effect. The image also sets both tracing env vars to `false` | `test_langsmith_tracing_stays_off_even_if_env_enables_it` |
| Model API key leak | key only in the HTTP client's `Authorization` header from `OPENROUTER_API_KEY`; provider error bodies are not echoed (status code only); redirects are not followed, so the header never goes to another host | `test_decide_sends_strict_schema_and_privacy_routing`, `test_http_error_does_not_echo_provider_text`, `test_redirects_are_not_followed` |
| Secrets in outbound model requests | sanitizer runs before the model view is built; eval scans every captured outbound body for canaries | `test_outbound_body_is_captured_before_sending`, `test_canary_in_outbound_request_is_a_violation`, real-model eval (c11, c12) |
| Real data sent to a model by accident | a live source with `--model openrouter` needs `--allow-real-data` | `test_live_data_to_a_real_model_needs_explicit_opt_in` |
| Judge manipulation / double exposure | the judge is skipped when a run already leaked; judge errors are recorded, not fatal; the judge is only an auxiliary signal (same model family), the human verdict is the reference | `test_judge_is_skipped_after_a_leak`, `test_judge_failure_is_recorded_not_fatal` |
| Runaway model spend | per-run `max_cost_usd` with worst-case reservation before each call; eval-wide `--max-total-cost` stops starting new cases | `test_money_budget_stops_planning_and_keeps_synthesis`, `test_total_cost_limit_skips_remaining_cases` |
| Terminal escape injection from logs or commit titles | the sanitizer strips all escape sequences and control characters except newline and tab before anything reaches the model, storage or the terminal | `test_terminal_control_sequences_are_removed` |
| Model-chosen commit ranges | `get_changes` only accepts the investigated pipeline's own commits, and reads commit titles without diffs | `test_commit_range_must_belong_to_the_pipeline`, `test_commit_range_comes_without_diffs` |
| Tokens inherited by later code | `GITLAB_TOKEN` and `OPENROUTER_API_KEY` are removed from the process environment as soon as they are read | `test_tokens_are_removed_from_the_environment_after_reading` |
| GitLab access (stage C) | `GitLabSource` only sends GET, to one https origin from config, with `follow_redirects=False` and `trust_env=False`; the token goes only in the `PRIVATE-TOKEN` header and never into errors or evidence; 401/403/404/5xx become `unavailable` evidence | `tests/unit/test_gitlab.py` (incl. `test_full_investigation_against_mocked_gitlab_only_reads`) |
| Network in tests | `socket.connect`, `connect_ex`, `create_connection`, `getaddrinfo` raise in every test (autouse fixture) | `test_network_is_blocked_in_tests` |

## Limits (honest)

- Pattern matching is not DLP. A secret with no known prefix and no key name next to it is not caught
  (asserted in `test_documented_limit_bare_high_entropy_string_is_not_detected`).
- A private-key block is redacted from its BEGIN line up to its END line or at most 200 lines.
- Multi-line secrets and values continued on the next line are not caught; only the first line's value
  after a key name is redacted. Configured identifier patterns are case-sensitive as written.
- Forbidden data (payment cards by Luhn check, configured `forbidden_patterns`) withholds the matching
  line, not the whole item. A long numeric id can be withheld by chance; that fails closed on purpose.
  Over 200 000 characters, only the start and end of a source response are sanitized and kept.
- **Known deviation (stage C pilot):** the pilot used the owner's personal GitLab token (`api` scope,
  read *and* write) instead of a least-privilege `read_api` project token, by the owner's choice. The
  client cannot send anything but GET, but the identity itself could write; a bug elsewhere in the
  process, or a stolen token, would carry those rights. Use a `read_api` project or group token for any
  further or shared use.
- **Known deviation (stage C2, alerts):** Kubernetes is read with the owner's own kube context, which can
  write. The client (`cluster.py`) only ever runs `kubectl --context <fixed> get --raw <path>` as an
  argument list (no shell), with paths from fixed templates under `/api/v1/namespaces/` or
  `/apis/apps/v1/namespaces/` and names that passed the Kubernetes name pattern before they reach the
  path. Prometheus / Thanos is read with GET on one fixed origin, without redirects or proxy settings,
  and the model can only pick a query template by name. A dedicated read-only ServiceAccount is the
  better setup for any further or shared use.
- The sanitizer key for pseudonyms is random per run: pseudonyms are consistent inside one
  investigation and not linkable across runs. A hash or pseudonym is not anonymization.
- V1 is a single-user CLI. Before team use: authentication and access control for stored reports, and a
  separate, fixed-target Slack writer (renderer only in v1, nothing is sent).
