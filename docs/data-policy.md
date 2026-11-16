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

## Before any real data (stage B/C)

Must be confirmed in writing first: the approved provider/endpoint (OpenRouter is the chosen provider),
the company account, data transfer rules, region, retention, sub-processors and use of data. An API key
or a personal subscription does not by itself meet these conditions. A local model would only cover part
of the data flow.
