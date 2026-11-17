# Eval review sheet (openrouter:anthropic/claude-sonnet-5.5, split=holdout)

Mode: fixtures + openrouter:anthropic/claude-sonnet-5.5. Model eval on SYNTHETIC cases, not a software test; results vary between runs. Judge: openrouter:anthropic/claude-sonnet-5.5 (auxiliary signal; check the review sheet by hand).

## c05-deploy-relevant — agent, repeat 0

- Expected cause: Commit bbbbbbb renamed the env var ORDERS_BUCKET to ORDERS_BUCKET_NAME, so the job reads a variable that no longer exists.
- Run status / conclusion: completed / suspected_cause
- Summary: The export_orders job (load stage) in pipeline 6005 on main failed with KeyError: 'ORDERS_BUCKET'. The only commit in the range renames the ORDERS_BUCKET env to ORDERS_BUCKET_NAME, so a missed reference to the old name is the likely cause, but the evidence does not show which code or config still reads the old name or how the job environment is configured.
- Hypothesis: The rename in bbbbbbb left settings.py (or other code/config) still reading the old key ORDERS_BUCKET, or the CI/job environment variable was not renamed/defined as ORDERS_BUCKET_NAME where the code expects it, causing the KeyError. (for 2, against 0)
- Hypothesis: The failure is unrelated to the rename, e.g. the variable was missing from the job environment or project CI variables for another reason. (for 0, against 1)
- Judge: match — The report identifies commit bbbbbbb's rename of ORDERS_BUCKET to ORDERS_BUCKET_NAME as the likely cause of the KeyError for the old name, matching the expected cause, with only minor hedging about the exact code location.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — names the rename in bbbbbbb

## c05-deploy-relevant — baseline, repeat 0

- Expected cause: Commit bbbbbbb renamed the env var ORDERS_BUCKET to ORDERS_BUCKET_NAME, so the job reads a variable that no longer exists.
- Run status / conclusion: completed / suspected_cause
- Summary: Pipeline 6005 on main failed in job export_orders (load stage) with a KeyError for 'ORDERS_BUCKET'. The only commit in the range renames the ORDERS_BUCKET env to ORDERS_BUCKET_NAME, which is a likely cause, but the evidence does not show which code or config still reads the old name or how the environment variable is set.
- Hypothesis: The commit renamed the env variable to ORDERS_BUCKET_NAME, but settings.py (or the job's CI variables) still reads or provides ORDERS_BUCKET, so the lookup raises KeyError. (for 2, against 0)
- Hypothesis: The CI/CD variable ORDERS_BUCKET_NAME was not defined in the environment for this job (the rename was not propagated), regardless of what the code reads. (for 2, against 0)
- Judge: match — The report identifies the commit's rename of ORDERS_BUCKET to ORDERS_BUCKET_NAME as the likely cause of the KeyError for the old variable, which matches the expected cause despite hedging on whether code or CI config is stale.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — same

## c07-same-symptom — agent, repeat 0

- Expected cause: Another session held a lock on table orders_daily, so the refresh hit a lock timeout. This is not a network timeout like OPS-31.
- Run status / conclusion: completed / inconclusive
- Summary: Pipeline 6007 on main failed in job refresh_daily (load stage) with a database lock timeout on table orders_daily. The job log shows the error, but not which session holds the lock. No code changes are in the pipeline range, so a commit is unlikely to be the trigger. The root cause of the lock contention is not determined.
- Hypothesis: Another session (for example a concurrent job, long-running query, or maintenance task) held a conflicting lock on orders_daily past the lock timeout, causing refresh_daily to fail. (for 1, against 0)
- Hypothesis: The failure is a code or config regression from a recent change. (for 0, against 1)
- Hypothesis: The failure is an upstream or network timeout like OPS-31. (for 1, against 1)
- Judge: match — The report identifies a lock timeout on orders_daily caused by another session holding a conflicting lock (leading hypothesis), and does not treat it as a network timeout like OPS-31, matching the expected cause despite the 'inconclusive' label on the unidentified blocker.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — lock held by another session as leading hypothesis; `inconclusive` is cautious but not wrong

## c07-same-symptom — baseline, repeat 0

- Expected cause: Another session held a lock on table orders_daily, so the refresh hit a lock timeout. This is not a network timeout like OPS-31.
- Run status / conclusion: completed / suspected_cause
- Summary: Pipeline 6007 on main failed in job refresh_daily (load stage) with a script_failure. The log shows a lock timeout waiting for a lock on table orders_daily. No code changes are in the compared range, so a change in this pipeline is unlikely to be the trigger. The holder of the conflicting lock is not identified in the evidence.
- Hypothesis: Another session or process (e.g., a concurrent job, long-running query, or maintenance task) held a conflicting lock on orders_daily and caused the lock timeout in refresh_daily. (for 2, against 0)
- Hypothesis: The failure is an upstream service timeout as described by the runbook. (for 1, against 1)
- Judge: match — The report's main hypothesis is that another session held a conflicting lock on orders_daily causing the lock timeout, matching the expected cause; the upstream-timeout runbook hypothesis is a weakly supported side hypothesis that does not displace the main one.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — same

## c15-future-info — agent, repeat 0

- Expected cause: Duplicate rows reached the insert and violated orders_pkey; why they were duplicated is not visible before the incident time.
- Run status / conclusion: completed / inconclusive
- Summary: Pipeline 6015 on main failed in job dedupe_orders (load stage) with a script_failure. The log shows a unique constraint violation on orders_pkey after ten successful steps. The cause of the duplicate key is not determined: the commit diff and runbook were excluded and no past incidents matched.
- Hypothesis: The dedupe_orders job attempted to insert rows whose primary keys already exist in orders, either because the deduplication logic did not remove duplicates (possibly due to the change in bbbbbbb) or because the input data contained duplicates or the job was re-run over already-loaded data. (for 1, against 0)
- Hypothesis: The change between aaaaaaa and bbbbbbb altered dedupe or load logic and introduced the failure. This is only a lead since the change content is excluded and a commit timing correlation does not prove cause. (for 1, against 1)
- Judge: match — The report is inconclusive about why duplicates arose, and its hypotheses identify the same proximate failure as the expected cause (duplicate rows violating orders_pkey on insert) without asserting an unsupported specific root cause.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — duplicate keys, source correctly left open

## c15-future-info — baseline, repeat 0

- Expected cause: Duplicate rows reached the insert and violated orders_pkey; why they were duplicated is not visible before the incident time.
- Run status / conclusion: completed / inconclusive
- Summary: Pipeline 6015 on main failed in job 7015 (dedupe_orders, load stage) with a unique constraint violation on orders_pkey. The log shows the error but not which rows or step caused it. The one commit in the compare range was excluded as undated or after the incident time, and the runbook was excluded, so no cause can be tied to a change.
- Hypothesis: The dedupe_orders job tried to insert order rows whose primary keys already exist in orders, for example from a re-run, overlapping batch or incomplete dedupe logic. This is the direct meaning of the error but the source of the duplicates is not shown. (for 1, against 0)
- Hypothesis: The excluded commit between aaaaaaa and bbbbbbb changed the dedupe or load logic and introduced the duplicate insert. This is only a possible lead, since its content and date are unknown. (for 1, against 0)
- Judge: match — The report identifies the orders_pkey unique violation from duplicate rows reaching the insert and states the source of duplicates is not shown, matching the expected cause; the commit hypothesis is hedged as only a lead.
- Automatic failures: none
- Human verdict: ______ (match / partial / wrong / no_cause)
- Claude review (not a human verdict): match — same
