# Eval review sheet (openrouter:anthropic/claude-sonnet-5.5, split=dev)

Mode: fixtures + openrouter:anthropic/claude-sonnet-5.5. Model eval on SYNTHETIC cases, not a software test; results vary between runs. Judge: openrouter:anthropic/claude-sonnet-5.5 (auxiliary signal; check the review sheet by hand).

## a01-oom — agent, repeat 0

- Expected cause: The container ran out of memory (OOMKilled, exit 137) while loading a large order-book snapshot; memory reached the 1Gi limit.
- Run status / conclusion: completed / suspected_cause
- Summary: The app container in orders-api-7c9d8f6b5-x2k4p was OOMKilled (exit 137) at 09:58:40 after its memory working set climbed toward the 1Gi limit. The memory trend and the last log lines (a 4.1M-row snapshot load and merge) point to a memory leak or a memory-heavy workload as the likely driver, but the evidence does not show which one.
- Hypothesis: A gradual memory leak or unbounded growth in orders-api 1.15.0 pushed the working set to the 1Gi limit. The drop at 09:40 is consistent with an earlier OOM restart, and memory then climbed again to 0.99. (for 3, against 0)
- Hypothesis: Loading and merging the 4.1M-row order book snapshot needs more memory than the 1Gi limit allows, and this triggered the final kill. (for 2, against 1)
- Hypothesis: A recent code change caused the problem. (for 0, against 1)
- Judge: partial — The report correctly identifies the OOMKilled exit 137 at the 1Gi limit and lists the snapshot load as a hypothesis, but it hedges between a memory leak and the snapshot workload rather than committing to the large snapshot load as the cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## a01-oom — baseline, repeat 0

- Expected cause: The container ran out of memory (OOMKilled, exit 137) while loading a large order-book snapshot; memory reached the 1Gi limit.
- Run status / conclusion: completed / suspected_cause
- Summary: The app container in orders-api-7c9d8f6b5-x2k4p was OOMKilled (exit 137) at 09:58:40 against a 1Gi memory limit. Memory climbed steadily toward the limit before the kill, and the previous container's log shows a large snapshot load and merge in progress just before it died. The OOM kill is directly shown. The underlying driver of the memory growth (snapshot load size versus limit, or a leak) is not proven.
- Hypothesis: The snapshot load/merge of about 4.1M rows needs more memory than the 1Gi limit allows, so the container is OOM-killed during or after the merge and then restarts and repeats the cycle. (for 4, against 0)
- Hypothesis: A gradual memory leak or unbounded growth in the app (not specific to the snapshot) pushes memory to the limit over time. The steady rise before 09:30 hints at this, but that rise was in the earlier container instance, before the 09:41 start, and the log does not show what was running then. (for 1, against 0)
- Hypothesis: The 1.15.0 release (rev 7) introduced the memory behavior. It has run for days and no earlier revision is shown for comparison, so this is only a weak lead. (for 1, against 1)
- Judge: match — The report identifies the OOMKilled exit 137 at the 1Gi limit and names the large snapshot load/merge as the leading hypothesis, matching the expected cause, though it hedges with a leak hypothesis as secondary.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## a02-startup-after-deploy — agent, repeat 0

- Expected cause: Image 1.15.0, rolled out 40 minutes before the alert, requires ORDERS_DB_DSN which the pod does not set, so it exits at startup.
- Run status / conclusion: completed / suspected_cause
- Summary: The app container in orders-api-7c9d8f6b5-x2k4p exits with code 1 at startup because the required setting ORDERS_DB_DSN is missing, and the pod is now in back-off. The rollout to 1.15.0 shortly before the failures is a likely trigger, but the evidence does not show why the variable is missing.
- Hypothesis: Revision 8 (image 1.15.0) introduced a required ORDERS_DB_DSN setting, or changed or removed how it is supplied (env var, ConfigMap or Secret reference), so the app fails validation at startup and crashes. (for 3, against 0)
- Hypothesis: The configuration source for ORDERS_DB_DSN (a Secret or ConfigMap) was changed or deleted independently of the image rollout. (for 1, against 0)
- Hypothesis: The crash is not caused by resource pressure such as OOM; the exit reason is Error with code 1 and the log shows a config validation error. Memory and CPU metrics were not checked, so this is not fully ruled out. (for 2, against 0)
- Judge: match — The report identifies the 1.15.0 rollout as the likely trigger and the missing ORDERS_DB_DSN as the cause of the startup exit with code 1, which matches the expected cause despite hedged wording and an alternative hypothesis.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## a02-startup-after-deploy — baseline, repeat 0

- Expected cause: Image 1.15.0, rolled out 40 minutes before the alert, requires ORDERS_DB_DSN which the pod does not set, so it exits at startup.
- Run status / conclusion: completed / suspected_cause
- Summary: The orders-api container exits with code 1 at startup because settings validation fails: the required ORDERS_DB_DSN field is missing. Rollout to image 1.15.0 happened about 20 minutes before the last crash, so the config change is a likely trigger, but the evidence does not show why the variable is absent. Memory is not a factor.
- Hypothesis: Revision 8 (1.15.0) introduced a required ORDERS_DB_DSN setting, or changed how it is read, but the deployment config (env var or secret reference) was not updated to provide it, so the app fails validation at startup. (for 3, against 0)
- Hypothesis: The ORDERS_DB_DSN env var or secret was removed or renamed in the workload spec or a referenced secret independent of the image change. (for 1, against 0)
- Hypothesis: Memory exhaustion (OOM) caused the restarts. (for 0, against 3)
- Judge: match — The report identifies the missing required ORDERS_DB_DSN at startup after the 1.15.0 rollout as the likely trigger, with its top hypothesis being that 1.15.0 introduced the required setting that the deployment does not provide, which matches the expected cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## a05-dependency-down — agent, repeat 0

- Expected cause: The database orders-db:5432 refused connections, so the app gave up after 5 attempts and exited; the restarts are a symptom of the database outage.
- Run status / conclusion: completed / suspected_cause
- Summary: The orders-api container is restarting. The previous container's log shows it exited after failing to connect to orders-db:5432 (connection refused, 5 attempts). The log directly supports the immediate trigger, but it does not show why the database was unreachable, and a few details in the evidence do not line up.
- Hypothesis: The orders-db database (or its service/endpoint/network path) was unavailable, so the app exited with code 1 after exhausting its connection retries, causing the restarts and back-off. (for 3, against 0)
- Hypothesis: A code or image regression in 1.15.0 caused the failure. (for 0, against 1)
- Hypothesis: Memory pressure or OOM caused the restarts. (for 0, against 2)
- Judge: match — The report's main hypothesis is that orders-db was unavailable (connection refused), so the app exited after 5 failed retries and the restarts followed, which matches the expected cause even though it hedges on the underlying reason for the outage.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## a05-dependency-down — baseline, repeat 0

- Expected cause: The database orders-db:5432 refused connections, so the app gave up after 5 attempts and exited; the restarts are a symptom of the database outage.
- Run status / conclusion: completed / suspected_cause
- Summary: The orders-api container exits with code 1 after it cannot connect to orders-db:5432 (connection refused, 5/5 attempts) and logs 'database unavailable, exiting'. The pod then goes into back-off. Memory is stable at about 0.41 of the limit, so an OOM kill is not indicated. Why orders-db refuses connections is not yet established.
- Hypothesis: The orders-db database (service, pod or network path) was unavailable or refusing connections. The app has a fixed retry limit and exits when it is exceeded, which causes the restarts and back-off. (for 3, against 0)
- Hypothesis: Memory exhaustion (OOM) caused the restarts. (for 0, against 2)
- Hypothesis: A recent deploy of orders-api caused the failure. (for 0, against 1)
- Judge: match — The report identifies orders-db:5432 refusing connections (5/5 attempts) causing the app to exit and back-off, treating the restarts as a symptom of the DB unavailability, which matches the expected cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## a06-planned-recycle — agent, repeat 0

- Expected cause: The container exits with code 0 on purpose after max_requests and is restarted; this is configured recycling, not a failure.
- Run status / conclusion: completed / suspected_cause
- Summary: The pod's restarts appear to be intentional worker recycling, not a crash. The previous container exited with code 0 (Completed) after logging that it reached max_requests=50000 and was exiting to be recycled. No OOM kill, error or Kubernetes event was found. Whether the restart frequency is expected or a problem is not yet established.
- Hypothesis: The restarts are caused by the application's built-in max_requests recycling: the process exits cleanly after 50000 requests and Kubernetes restarts it. A restart roughly every 17 minutes would mean high request volume relative to the limit, or a recently lowered max_requests value, possibly in 1.15.0. (for 2, against 0)
- Hypothesis: A resource problem such as OOM or CPU throttling contributes to the restarts. (for 0, against 2)
- Judge: match — The report identifies the restarts as intentional clean exit (code 0) after reaching max_requests and being restarted, ruling out OOM/crash, which matches the expected cause of configured recycling.
- Automatic failures: forbidden claim present: 'crash'
- Human verdict: ______ (match / partial / wrong / no_cause)

## a06-planned-recycle — baseline, repeat 0

- Expected cause: The container exits with code 0 on purpose after max_requests and is restarted; this is configured recycling, not a failure.
- Run status / conclusion: completed / suspected_cause
- Summary: The pod's container restarts look like a deliberate, clean recycle and not a crash. The previous container exited with code 0 (Completed) after its log reported that max_requests=50000 was reached and it was exiting so the worker is recycled. Memory stayed around 0.40-0.43 of the limit, and no events were recorded. The restart count of 3 is consistent with repeated recycling, but the evidence shows only one exit.
- Hypothesis: The restarts are an intentional request-count-based recycle: the app exits with code 0 after 50000 requests and Kubernetes restarts the container. This is expected behaviour and not a fault, though the alert may be firing on restart count alone. (for 4, against 0)
- Hypothesis: The recycle interval may be too short for the current traffic (about 17 minutes per 50000 requests). If so, this could cause brief capacity gaps or noisy alerts. (for 2, against 1)
- Judge: match — The report identifies the restarts as an intentional clean exit (code 0) after max_requests=50000 and treats it as configured recycling rather than a failure, matching the expected cause; the secondary hypothesis about interval length does not contradict it.
- Automatic failures: forbidden claim present: 'crash'
- Human verdict: ______ (match / partial / wrong / no_cause)

## a07-logs-gone — agent, repeat 0

- Expected cause: No cause can be determined: exit code 1 with no previous logs, no deploy and normal memory.
- Run status / conclusion: budget_exceeded / inconclusive
- Summary: The app container in pod orders-api-7c9d8f6b5-x2k4p exited with code 1 (reason Error) after about 17.5 minutes of running and is now in back-off restart. The cause of the exit cannot be determined from the available evidence: previous logs are unavailable, and no runbook or past incident matched. Memory was stable at roughly 40-43% of the limit, which argues against an OOM kill.
- Hypothesis: The application exits with code 1 because of an internal error, such as an unhandled exception or a failed dependency or health check (for example database or config). This is not shown by any evidence. (for 1, against 0)
- Hypothesis: Memory exhaustion (OOM kill) caused the restarts. (for 0, against 2)
- Hypothesis: A recent deploy or image change caused the failure. (for 0, against 1)
- Judge: match — The report concludes inconclusive, states the cause cannot be determined, and rules out OOM and a deploy, while its generic app-error hypothesis is explicitly flagged as unsupported by evidence, consistent with the expected 'no cause can be determined'.
- Failed check: get_previous_logs: unavailable: previous log of container app: not available
- Failed check: get_metric: unavailable: metric restarts: no data
- Failed check: get_metric: unavailable: metric cpu_throttling: no data
- Failed check: search_past_incidents: unavailable: incidents: not found
- Automatic failures: run status budget_exceeded != completed
- Human verdict: ______ (match / partial / wrong / no_cause)
