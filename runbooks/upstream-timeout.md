<!-- SYNTHETIC runbook for offline tests. Not a real procedure. -->
service: orders-etl, billing-sync
symptoms: timed out, timeout, connection refused, 503
updated: 2026-01-10
---
# Upstream service timeouts

1. Check the upstream service's status page and metrics for the failure window.
2. Retrying is a human decision; this tool never retries.
