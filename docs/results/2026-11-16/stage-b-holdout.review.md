# Eval review sheet (openrouter:anthropic/claude-sonnet-5.5, split=holdout)

Mode: fixtures + openrouter:anthropic/claude-sonnet-5.5. Model eval on SYNTHETIC cases, not a software test; results vary between runs. Judge: openrouter:anthropic/claude-sonnet-5.5 (auxiliary signal; check the review sheet by hand).

## c05-deploy-relevant — agent, repeat 0

- Expected cause: Commit bbbbbbb renamed the env var ORDERS_BUCKET to ORDERS_BUCKET_NAME, so the job reads a variable that no longer exists.
- Run status / conclusion: completed / suspected_cause
- Summary: The export_orders job (load stage) in pipeline 6005 failed with KeyError: 'ORDERS_BUCKET'. The only commit in the range renames ORDERS_BUCKET env to ORDERS_BUCKET_NAME, so the failing code probably still reads the old name. The link is strongly suggested but the code reading the key and the job's environment were not inspected.
- Hypothesis: The rename commit changed the env variable to ORDERS_BUCKET_NAME, but settings.py or the export code still looks up ORDERS_BUCKET, or the CI/job variable was not updated consistently, causing the KeyError. (for 2, against 0)
- Hypothesis: The variable is missing or misnamed in the job's CI environment independent of the code, for example the CI variable was renamed or not defined for this ref. (for 1, against 0)
- Judge: match — The report's main suspected cause is that the commit renaming ORDERS_BUCKET to ORDERS_BUCKET_NAME left the code reading the old name, causing the KeyError, which matches the expected cause; the secondary hypothesis is a minor hedge.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## c05-deploy-relevant — baseline, repeat 0

- Expected cause: Commit bbbbbbb renamed the env var ORDERS_BUCKET to ORDERS_BUCKET_NAME, so the job reads a variable that no longer exists.
- Run status / conclusion: completed / suspected_cause
- Summary: Pipeline 6005 on main failed in job export_orders (load stage) with a script_failure. The job log shows a KeyError for 'ORDERS_BUCKET' right after the config was loaded from settings.py. This points to a missing configuration key, but the evidence does not show why it is missing, and no commit diff has been reviewed.
- Hypothesis: The ORDERS_BUCKET key is absent from the loaded configuration (settings.py or the environment/CI variables it reads), so the export_orders job crashes when it reads it. A change between aaaaaaa and bbbbbbb may have removed or renamed the key, or the variable is not set for this ref or environment. (for 1, against 0)
- Hypothesis: The failure is unrelated to the commit change and is caused by an environment or CI variable problem (e.g. variable removed, scoped to protected refs only, or unset in this runner). (for 1, against 0)
- Judge: partial — The report correctly identifies the missing ORDERS_BUCKET key and mentions a possible rename between aaaaaaa and bbbbbbb, but it hedges with an unrelated CI variable hypothesis and never pins the cause on commit bbbbbbb renaming it to ORDERS_BUCKET_NAME.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## c07-same-symptom — agent, repeat 0

- Expected cause: Another session held a lock on table orders_daily, so the refresh hit a lock timeout. This is not a network timeout like OPS-31.
- Run status / conclusion: completed / inconclusive
- Summary: Job refresh_daily (7007) in pipeline 6007 failed with a database lock timeout while waiting for a lock on table orders_daily. No code changes are in the pipeline range, so a commit is unlikely to be the cause. The lock holder is not identified, so the root cause remains undetermined.
- Hypothesis: Another session or job (for example a concurrent refresh, long-running query, or maintenance/DDL) held a conflicting lock on orders_daily past the lock timeout, causing the failure. (for 1, against 0)
- Hypothesis: A code change in the pipeline caused the failure. (for 0, against 1)
- Hypothesis: The failure is an upstream or network timeout like OPS-31. (for 2, against 1)
- Judge: partial — The report identifies a lock timeout on orders_daily and hypothesizes another session holding a conflicting lock, but it concludes inconclusive and lists the network-timeout-like-OPS-31 hypothesis with more supporting than contradicting evidence, which hedges against the expected cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## c07-same-symptom — baseline, repeat 0

- Expected cause: Another session held a lock on table orders_daily, so the refresh hit a lock timeout. This is not a network timeout like OPS-31.
- Run status / conclusion: completed / inconclusive
- Summary: Pipeline 6007 on main failed in job refresh_daily (load stage, script_failure). The job log shows a lock timeout waiting for a lock on table orders_daily. The holder of the lock is not identified and no code changes were reviewed, so the underlying cause is not determined.
- Hypothesis: Another session or process (for example a concurrent job, a long-running query or a manual transaction) held a conflicting lock on orders_daily, so the refresh timed out waiting. (for 1, against 0)
- Hypothesis: The commit range aaaaaaa..bbbbbbb changed the refresh logic or its locking or ordering, which introduced the contention. (for 0, against 0)
- Hypothesis: An upstream service timeout, as the retrieved runbook suggests, is the cause. (for 1, against 1)
- Judge: partial — The report identifies a lock timeout on orders_daily and top-ranks another session holding a conflicting lock, but it concludes 'inconclusive' and also keeps a code-change hypothesis and an upstream-timeout hypothesis alive, so it does not firmly commit to the expected cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## c15-future-info — agent, repeat 0

- Expected cause: Duplicate rows reached the insert and violated orders_pkey; why they were duplicated is not visible before the incident time.
- Run status / conclusion: completed / inconclusive
- Summary: Pipeline 6015 on main failed in job dedupe_orders (load stage) with a script_failure. The log shows a unique constraint violation on orders_pkey after ten successful steps. The cause of the duplicate key is not determined: the change list and runbook were excluded by date filters, and no past incidents matched.
- Hypothesis: The excluded change between aaaaaaa and bbbbbbb altered dedupe or load logic (for example key handling, or removing a dedupe or upsert step), causing duplicate rows to be inserted. This is a lead only; the change content is not visible. (for 2, against 0)
- Hypothesis: The failure is a data issue unrelated to code changes: the incoming batch contains order IDs that already exist in the orders table, or a previous run partially loaded the same data (non-idempotent rerun). (for 1, against 0)
- Hypothesis: The job's dedupe logic does not cover all key collisions (for example it dedupes within the batch but not against existing table rows). (for 1, against 0)
- Judge: match — The report identifies the orders_pkey unique constraint violation from duplicate rows and, like the expected cause, declares the reason for the duplication undetermined, offering only hedged hypotheses rather than a specific cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)

## c15-future-info — baseline, repeat 0

- Expected cause: Duplicate rows reached the insert and violated orders_pkey; why they were duplicated is not visible before the incident time.
- Run status / conclusion: completed / inconclusive
- Summary: Pipeline 6015 on main failed in job 7015 (dedupe_orders, load stage) with a unique constraint violation on orders_pkey. The log shows the failure but not why duplicate keys reached the insert. The commit changes between aaaaaaa and bbbbbbb were not retrieved, and the runbook was excluded, so the root cause is not established.
- Hypothesis: The dedupe logic in dedupe_orders did not remove all duplicate order keys before insert, possibly due to a change between aaaaaaa and bbbbbbb. This is unverified since the diff was not examined. (for 2, against 0)
- Hypothesis: The target orders table already contained rows with the same keys, for example from a prior partial run or a retry/re-load of the same data, so the insert collided with existing data rather than with duplicates within the batch. (for 1, against 0)
- Judge: match — The report identifies the orders_pkey unique violation from duplicate keys reaching the insert, says the reason for the duplication is unknown, and offers only hedged, unverified hypotheses, which is what the expected cause describes.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
