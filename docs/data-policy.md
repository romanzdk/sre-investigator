# Data policy

## What exists in stage A

Only synthetic data: `evals/cases`, `runbooks`, test fixtures. Every case file has `"synthetic": true`;
`FixtureSource` refuses a file without it. Canary "secrets" in tests are fake.

No company data, no credentials, no LLM provider, no network.

## Data flow

```text
source ─raw─> dispatcher (memory only) ─sanitize─> evidence ─┬─> model view (truncated, size-limited)
                                                             ├─> SQLite (evidence table)
                                                             └─> report references
trace: metadata only (names, statuses, durations, counts, versions) — no content
```

Raw source responses exist only in memory during one tool call. They are not logged. Unexpected errors
are stored by exception type name and code location only; expected source errors (unavailable, unsupported, timeout) keep
their short reason, sanitized, in the evidence `detail`.

The sanitizer (`sanitize-v2`) redacts known credential formats, URL credentials and secret query
parameters, replaces emails and configured identifiers (`pseudonymize_patterns`) with per-run pseudonyms,
withholds each line that holds forbidden data (payment cards, `forbidden_patterns`), and withholds the
whole content if the sanitizer itself fails.

## Storage and retention

- `var/investigations.sqlite3` (0600, directory 0700) holds sanitized runs, evidence, tool-call metadata
  and reports. `var/trace.jsonl` (0600) holds trace metadata. Both are git-ignored and not in the image.
- A run is inserted as `running` first and only marked finished at the end, so a crash never looks
  `completed`. Ctrl-C and SIGTERM are saved as `cancelled`; SIGKILL or power loss leaves `running`.
- `sre-investigator purge` deletes runs (with their evidence, tool calls and reports) and trace lines
  older than `retention_days` (default 14 — a placeholder; the real period must come from the data
  owner). The database runs with `secure_delete` on and purge then runs `VACUUM` (reported if it fails
  because the database is busy or the disk is full), but SQLite gives no guarantee of physical erasure, and copies in backups,
  exported `--out` reports or disk snapshots are not touched.
- SQLite has no encryption or access control. Protect the disk (full-disk encryption) and backups.

## Stage B data flow (synthetic data only)

With `--model openrouter`, the system prompt and the sanitized model view (evidence content, scope,
failed checks, budget) are sent to OpenRouter, which routes to a provider of Claude Sonnet 5.5. Only the
synthetic eval cases have been sent. Requests ask OpenRouter to route only to zero-data-retention
endpoints that do not collect data (`zdr: true`, `data_collection: "deny"`); this is a routing request
to OpenRouter, verified by OpenRouter's account settings, not by this code. The API key is read from the
`OPENROUTER_API_KEY` environment variable by the HTTP client only; it is never in prompts, evidence,
traces, reports or the repository. During evals every outbound request body is captured before sending
and scanned for the case's canaries. The AI judge receives the expected cause (ground truth) and the
report text; it never sees the agent's tools or sources.

## Stage C pilot (real data)

On 2026-11-16 the data owner approved sending **sanitized** GitLab data (pipeline status, failed-job log
excerpts, commit titles) from one private GitLab project to OpenRouter (zero-data-retention routing) for
a manual, single-user pilot. Rules that held during the pilot:

- `investigate --model openrouter` on a live source needs `--allow-real-data`.
- The live config (internal host, project ids) and all run data (SQLite, trace, report files) live
  outside the repository, under `~/.config/sre-investigator/`, with 0700/0600 permissions.
- Nothing from the pilot — reports, logs, hostnames, project names — is committed to this repository.
- Internal host and service names that appear in CI logs are not pseudonymised; the approval covers
  them. Configure `pseudonymize_patterns` if that is not acceptable.

## Before wider use

Must be confirmed in writing first, beyond the pilot approval: the approved provider/endpoint (OpenRouter is the chosen provider),
the company account, data transfer rules, region, retention, sub-processors and use of data. An API key
or a personal subscription does not by itself meet these conditions. A local model would only cover part
of the data flow.
