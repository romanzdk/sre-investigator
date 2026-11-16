<!-- SYNTHETIC runbook for offline tests. Not a real procedure. -->
service: orders-etl, billing-sync
symptoms: permission denied, access denied, forbidden, 403
updated: 2026-01-15
---
# Permission errors

1. Check whether the service account's role or token was rotated recently.
2. Check the grants on the target schema.
