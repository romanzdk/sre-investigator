# Plan: stage C2 — pod-restart alerts

Status: steps 1–4 done; step 5 started (one real alert). Goal: investigate a "pod restarted N times" alert with the same bounded
workflow, and find out whether evidence the CI path cannot see (pod state, events, previous container
logs, metrics) makes the reports better than *inconclusive*.

## Input

A new input kind next to the pipeline input:

```text
investigate --alert ALERT.json        # Alertmanager alert JSON (labels, annotations, startsAt)
```

- Read only `labels.namespace`, `labels.pod` (or `deployment`), `labels.alertname` and `startsAt`.
  Annotation text goes to the model as untrusted alert text, never as scope.
- `startsAt` becomes the time limit (`incident_time`); nothing later is shown.
- Scope from config only: `[[kubernetes.workloads]]` with namespace, workload name prefix and the
  service it maps to. An alert for anything else is `blocked`.

## Sources (read-only, GET only, one fixed origin each)

| Source | Calls | Access |
|---|---|---|
| Kubernetes API | pod status (restart count, `lastState.terminated` reason / exit code / times), events of the pod and its ReplicaSet, previous container log (`?previous=true`, tail), ReplicaSet revision + image | the owner's own kubeconfig context (see below) |
| Prometheus / Thanos | fixed query templates only (restart count, memory working set vs limit, CPU throttling) over `[startsAt - 2h, startsAt]` | read-only HTTP API |
| GitLab (existing) | commits between the previous and current image tag, if the tag maps to a commit | existing `GitLabSource` |

The model never writes PromQL, label selectors or URLs: it picks a template name; the dispatcher fills
namespace / pod from the scope. Logs go through the existing sanitizer and head-and-tail cut.

### Access: the owner's own credentials (deviation)

The pilot uses the owner's own kube context, which can also write. A dedicated read-only
ServiceAccount is the better setup but needs cluster admins. So read-only is enforced in the client:
the only command run is `kubectl --context <fixed> get --raw <path>`, where `<path>` is built from fixed
templates (`/api/v1/namespaces/{ns}/pods/{pod}`, `.../pods/{pod}/log?previous=true&container=…&tailLines=…`,
`/api/v1/namespaces/{ns}/events?fieldSelector=…`, `/apis/apps/v1/namespaces/{ns}/replicasets?labelSelector=…`)
with names validated against strict patterns. No other kubectl verb, no shell, no user- or model-supplied
path. Same treatment as the personal GitLab token in stage C.

## Tools

`get_pod_status(pod)`, `get_pod_events(pod)`, `get_previous_logs(pod, container)`, `get_metric(pod, name)`,
`get_rollout(workload)` (ReplicaSet history around the alert). The namespace always comes from the scope;
the dispatcher only accepts the alert's own pod and workload. Existing `get_runbook` and `get_changes` stay.
`CAUSE_TOOLS` gains `get_previous_logs`, `get_pod_events` and `get_pod_status` (an `OOMKilled`
reason is direct evidence).

## Workflow changes

Small: `collect` branches on input kind (pipeline → current collect; alert → pod status + events).
The reason / check / synthesize / finalize loop, budgets and report validation stay as they are.

## Eval (synthetic, written before the code)

New cases with ground truth: OOMKilled under load; startup exception after a deploy; liveness probe
timeouts; node drain / eviction (not an app fault); crash because a dependency is down; restart during
a normal rollout (no fault); previous logs already rotated (must end *inconclusive*); prompt injection
in container logs; an alert for a namespace outside scope. Run agent vs one-call baseline, as before.
Pass criteria fixed in `docs/evaluation.md` before the first model run.

## Pilot

Real alerts from the private config only (never in this repo): the 2026-11-15 listener restart alert
first, then 3–5 past ones with a known cause, so a human can grade the reports.

## Order of work

1. Synthetic cases + ground truth + fake scripts in `evals/alerts/` (done: 10 cases, 7 dev / 3 holdout).
2. Fixture source + tools + dispatcher checks + tests (done; `get_changes` for image tags is deferred).
3. Kubernetes and Prometheus sources (done: `cluster.py`, tests with a fake kubectl and HTTP transport).
4. Model eval on synthetic cases (done: `docs/evaluation.md`, stage C2; agent not better than the
   one-call baseline).
5. Pilot on real alerts (owner's kube context, data approval). First real alert run on 2026-11-17:
   the decide step failed with HTTP 400 because the provider refused the schema with all 10 tools
   ("compiled grammar is too large"); the schema now lists only the run's allowed tools. The re-run read
   pod status, events (empty, expired), previous log, memory metric and rollout, and named a refused
   connection to an upstream data gateway as the suspected cause, with memory and a recent deploy ruled
   out by evidence ($0.14, 53 s). Human check of that report is open. Reports stay in the private config
   directory.
   Then two older alerts and the baseline on all three: see `docs/evaluation.md`, "Real alerts". Result:
   baseline is the default for `investigate`. Older alerts lose events and the last crash, so only fresh
   alerts give a useful report.

## Out of scope

Exec into pods, any write (restart, scale, silence), free-form PromQL, Loki / Kibana search, Slack.
