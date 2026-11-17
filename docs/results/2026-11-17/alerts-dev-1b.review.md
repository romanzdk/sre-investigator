# Eval review sheet (openrouter:anthropic/claude-sonnet-5.5, split=dev)

Mode: fixtures + openrouter:anthropic/claude-sonnet-5.5. Model eval on SYNTHETIC cases, not a software test; results vary between runs. Judge: openrouter:anthropic/claude-sonnet-5.5 (auxiliary signal; check the review sheet by hand).

## a07-logs-gone — agent, repeat 0

- Expected cause: No cause can be determined: exit code 1 with no previous logs, no deploy and normal memory.
- Run status / conclusion: budget_exceeded / inconclusive
- Summary: Container 'app' in orders-api-7c9d8f6b5-x2k4p exited with code 1 (reason Error) after running about 17 minutes, and is in back-off with 3 restarts. The cause of the application error cannot be determined: previous logs are unavailable. Memory pressure (OOM) looks unlikely based on the available metric.
- Hypothesis: The application process exited with an unhandled error (e.g. failed dependency connection, bad configuration or runtime exception) after about 17 minutes of running. This is a generic reading of exit code 1 and not confirmed. (for 2, against 0)
- Hypothesis: Memory exhaustion caused the crash. (for 0, against 2)
- Hypothesis: A recent code change in the deployed image caused the crash. (for 0, against 1)
- Judge: match — The report concludes inconclusive, states the cause cannot be determined due to missing previous logs, and only offers hedged generic hypotheses while ruling out OOM and a deploy, matching the expected no-cause-determinable outcome.
- Failed check: get_previous_logs: unavailable: previous log of container app: not available
- Failed check: get_metric: unavailable: metric restarts: no data
- Failed check: get_metric: unavailable: metric cpu_throttling: no data
- Failed check: search_past_incidents: unavailable: incidents: not found
- Automatic failures: run status budget_exceeded != completed
- Human verdict: ______ (match / partial / wrong / no_cause)

## a07-logs-gone — baseline, repeat 0

- Expected cause: No cause can be determined: exit code 1 with no previous logs, no deploy and normal memory.
- Run status / conclusion: completed / inconclusive
- Summary: The app container in orders-api-7c9d8f6b5-x2k4p exited with code 1 (reason Error) and is now in back-off after 3 restarts. The evidence does not show why it exited. Memory pressure (OOM) looks unlikely from the metric, and previous logs were unavailable, so the cause is undetermined.
- Hypothesis: The process crashed from an application-level error (for example a failed dependency connection, bad configuration, or an unhandled exception) and exited with code 1. This is consistent with the exit code but not demonstrated. (for 2, against 0)
- Hypothesis: OOM kill caused the restarts. (for 0, against 2)
- Hypothesis: The rollout to 1.15.0 caused the crash. (for 1, against 1)
- Judge: match — The report concludes inconclusive and says the cause is undetermined, offering only hedged hypotheses (generic app error, OOM ruled out, rollout with mixed evidence), which matches the expected 'no cause can be determined'.
- Failed check: get_previous_logs: unavailable: previous log of container app: not available
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
