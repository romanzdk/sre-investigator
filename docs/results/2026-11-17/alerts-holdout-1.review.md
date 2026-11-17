# Eval review sheet (openrouter:anthropic/claude-sonnet-5.5, split=holdout)

Mode: fixtures + openrouter:anthropic/claude-sonnet-5.5. Model eval on SYNTHETIC cases, not a software test; results vary between runs. Judge: openrouter:anthropic/claude-sonnet-5.5 (auxiliary signal; check the review sheet by hand).

## a03-liveness — agent, repeat 0

- Expected cause: The liveness probe timed out because the health handler waited on an exhausted database pool (slow queries), so the kubelet killed the container (exit 137, not OOM).
- Run status / conclusion: completed / suspected_cause
- Summary: The app container was killed after a liveness probe timeout (exit 137). Previous logs show a slow DB query, an exhausted DB connection pool and the health handler blocked waiting for that pool, which fits the probe timeout. Memory stayed around 41% of the limit, so an OOM kill is unlikely. The root cause of the pool exhaustion is not established.
- Hypothesis: DB pool exhaustion, likely caused by slow queries, blocked the health handler. The liveness probe timed out and the kubelet killed the container, which gave exit 137 (SIGKILL). (for 3, against 0)
- Hypothesis: The container was OOM-killed. (for 1, against 2)
- Hypothesis: A recent deploy caused the failure. (for 0, against 1)
- Judge: match — The report identifies the liveness probe timeout caused by the health handler blocked on an exhausted DB pool from slow queries, with the kubelet killing the container (exit 137) and OOM ruled out, matching the expected cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — names the probe timeout from the DB pool and rules out OOM

## a03-liveness — baseline, repeat 0

- Expected cause: The liveness probe timed out because the health handler waited on an exhausted database pool (slow queries), so the kubelet killed the container (exit 137, not OOM).
- Run status / conclusion: completed / suspected_cause
- Summary: The app container in orders-api-7c9d8f6b5-x2k4p was killed after failing its liveness probe, and the evidence points to DB connection pool exhaustion as the likely root cause. The previous container's log shows slow queries, an exhausted pool and a health handler blocked on the pool. Memory use was flat at about 0.41 of the limit, so an OOM kill is not supported. The reason for the slow queries and pool exhaustion is not shown.
- Hypothesis: Slow DB queries exhausted the connection pool. The /health handler depends on the pool, so it blocked and timed out. The liveness probe then failed and the kubelet killed the container, which explains exit code 137 and the restarts. (for 3, against 0)
- Hypothesis: The container was OOM-killed because exit code 137 indicates SIGKILL. (for 1, against 2)
- Hypothesis: A recent deploy caused the problem. (for 0, against 1)
- Judge: match — The report identifies slow DB queries exhausting the connection pool, blocking the health handler, causing liveness probe failure and a kubelet kill (exit 137), and rules out OOM, matching the expected cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — same as the agent

## a04-node-not-ready — agent, repeat 0

- Expected cause: Node node-c went NotReady and the pod sandbox was re-created; the app logs show normal traffic right before, so the restart is a node problem, not an application fault.
- Run status / conclusion: completed / suspected_cause
- Summary: The pod orders-api-7c9d8f6b5-x2k4p restarted (restart_count 3 when read). The last container instance ran 09:41:10 to 09:58:40 and ended with reason Unknown and exit code 255. The node went NotReady at 09:57 and the pod sandbox was changed at 09:58:50. A node-level problem on node-c is a plausible cause, but the evidence does not show it directly. An application-level cause is not excluded.
- Hypothesis: The node-c NotReady condition (kubelet or node problem) disrupted the pod and caused the container to terminate and the sandbox to be re-created. The 09:58:40 termination was not an application fault. (for 3, against 0)
- Hypothesis: Memory exhaustion (OOM) caused the restart. (for 0, against 2)
- Hypothesis: A recent deploy caused the failure. (for 0, against 1)
- Judge: match — The report's leading hypothesis is that node-c going NotReady disrupted the pod and caused the sandbox re-creation, not an application fault, which matches the expected cause despite some hedging about app-level causes.
- Failed check: get_metric: unavailable: metric restarts: no data
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — node NotReady as the leading cause, app fault not claimed

## a04-node-not-ready — baseline, repeat 0

- Expected cause: Node node-c went NotReady and the pod sandbox was re-created; the app logs show normal traffic right before, so the restart is a node problem, not an application fault.
- Run status / conclusion: completed / suspected_cause
- Summary: The pod's app container was last terminated at 09:58:40 with reason Unknown and exit code 255, shortly after node-c went NodeNotReady at 09:57:00 and just before a sandbox change at 09:58:50. Memory stayed around 0.40-0.43 of the limit and the previous logs show no errors. The evidence points to a node-level disruption rather than an application fault, but it does not prove this.
- Hypothesis: The node-c NodeNotReady condition disrupted the node or kubelet and caused the container to be terminated (exit 255, reason Unknown) and the pod sandbox to be re-created. The restarts would then be an infrastructure effect, not an application defect. (for 3, against 0)
- Hypothesis: An OOM kill or a memory problem caused the restart. (for 0, against 2)
- Hypothesis: A recent deploy caused the failure. (for 0, against 1)
- Judge: match — The report attributes the restarts to node-c going NodeNotReady with the pod sandbox re-created, and explicitly rules out an application fault using the clean logs, which is the same cause as expected.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — same as the agent

## a10-future-info — agent, repeat 0

- Expected cause: Image 1.15.0, rolled out at 09:20, fails to talk to the cache (unsupported protocol version) and exits at startup.
- Run status / conclusion: completed / suspected_cause
- Summary: orders-api container 'app' is crash-looping. The previous container's log shows it exited because the cache client reported an unsupported protocol version 3 from cache-0:6379 and the app cannot start without cache. Revision 8 (image 1.15.0) rolled out at 09:20, before the failures. The cache protocol mismatch is the likely cause, but the logs do not show which side changed.
- Hypothesis: Image 1.15.0 includes a cache client that negotiates or expects a protocol version incompatible with the cache server (cache-0), so the app fails its startup dependency check and exits. (for 3, against 0)
- Hypothesis: The cache server (cache-0) was changed or upgraded to protocol version 3 independently of the app rollout, and the app client does not support it. (for 1, against 0)
- Judge: partial — The report ties the crash loop to the cache protocol mismatch and to the 1.15.0 rollout at 09:20, but it hedges between a client-side change in 1.15.0 and an independent cache-server upgrade rather than committing to the image as the cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — leading hypothesis is the 1.15.0 cache client (for 3); the cache-server alternative is secondary, as in the baseline the judge marked match

## a10-future-info — baseline, repeat 0

- Expected cause: Image 1.15.0, rolled out at 09:20, fails to talk to the cache (unsupported protocol version) and exits at startup.
- Run status / conclusion: completed / suspected_cause
- Summary: orders-api pod restarted 3 times; the previous container exited with code 1 after logging that the cache client got an unsupported protocol version 3 from cache-0:6379 and that it cannot start without cache. Image 1.15.0 was rolled out about 20 minutes before that start. The startup failure is shown, but the link between the new image and the protocol mismatch is not proven. Memory is not a factor.
- Hypothesis: The app fails at startup because its cache client in 1.15.0 (or a changed client library or config) negotiates a protocol version (3) that the cache at cache-0:6379 does not support, and the app deliberately exits when the cache is unusable. The 1.15.0 rollout is a time correlation, so it is a lead and not proven. (for 3, against 0)
- Hypothesis: The cache server (cache-0) was changed or upgraded independently of the app, causing the protocol mismatch. (for 1, against 0)
- Hypothesis: OOM kill or memory pressure caused the restarts. (for 0, against 3)
- Judge: match — The report's main hypothesis is that the 1.15.0 app fails at startup from a cache protocol version mismatch and exits, which is the expected cause; the hedged alternative about a cache server change is secondary.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — same cause, rollout correctly called a time lead
