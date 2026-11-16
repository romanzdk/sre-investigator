<!-- SYNTHETIC runbook for offline tests. Not a real procedure. -->
service: orders-etl, billing-sync
symptoms: missing column, does not exist, schema
updated: 2026-02-01
---
# Load fails on a missing or renamed column

1. Compare the failing job's SQL with the latest upstream schema change.
2. Check whether a recent commit dropped or renamed the column.
3. Suggested for a human: `dbt run --select <model>` after the schema is fixed.
