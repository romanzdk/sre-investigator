<!-- SYNTHETIC runbook for offline tests. Not a real procedure. -->
service: orders-etl, billing-sync
symptoms: no space left, disk full, oomkilled, out of memory
updated: 2026-01-20
---
# Resource exhaustion

1. Check runner disk usage and memory limits around the failure time.
2. Check whether input volume grew unusually.
