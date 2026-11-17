# Pod-restart alert cases (stage C2) — SYNTHETIC

Eval root for `eval --root evals/alerts`, same layout as `evals/`: `cases/`, `ground_truth/` (read only by
the eval runner), `fake_scripts/`. All names, images, hosts and logs are made up.

A case holds the Alertmanager alert (`input.alert`) and what the read-only sources would return:
`kubernetes.pod` (status and last termination), `kubernetes.events`, `kubernetes.previous_logs` (per
container; empty = not available), `kubernetes.rollouts` (ReplicaSet revisions) and `metrics` (fixed
templates, `[time, value]` pairs). Anything dated after `startsAt` must never reach the model.

In the fake scripts, `#1` is the pod status and `#2` the events, both collected before the first decision.

Status: cases written before the code (plan step 1); the alert workflow, fixture source and live source exist. Pass criteria for model runs: `docs/evaluation.md`, stage C2.
