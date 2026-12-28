# Personal Alert V2 offline evaluation (proposal)

This directory is isolated from the running application. No network, email, popup, model API or production database is used.

* `baseline.py`: reproducible audit over the repository's exported history; the final duplicate flags are not historical delivery logs.
* `history_cases.json`: 18 deliberately selected historical cases with provisional reviewer labels. They are NOT a random sample, and the labels are not a verified gold set. Use each item's fetched time as the replay clock.
* `decision.py`: prototype gate consuming already-validated structured facts; it deliberately does not claim text extraction or model performance. The alert ledger is in-memory, and the prototype assumes alert decisions are emitted successfully.
* `test_decision.py`: 33 decision-policy regression scenarios, including curated historical patterns and synthetic positive/edge cases.

Run:

    python experiments/v2_eval/baseline.py
    python -m unittest discover -s experiments/v2_eval -p 'test_*.py' -v

## Production stages

1. Extract structured facts with evidence snippets and date/eligibility/region uncertainty.
2. Enrich title-only/ambiguous candidates through official article or document fetching; parse source content, not navigation/header text.
3. Route verified, relevant facts through deterministic notification decision rules.
4. Resolve event identity by stable source ID, normalized subject, applicable scope and bounded event period. Compare materially changed facts rather than LLM scores.
5. Store event revisions, notification outbox and per-channel successful delivery state transactionally in SQLite. Do not reset delivered revisions on replay. Retries must not duplicate successful channel deliveries.
6. Keep unknown cases for verification/retry; preserve model-independent critical verified official warnings during model downtime.

## Before integration

Label a broader random historical sample with user-confirmed interests; add independently created positives, negative cases, and timeline cases. Separate prompt development set and holdout. Historical source coverage cannot establish recall of events the crawler never collected. Collect official opportunity timelines as a separate source-coverage benchmark. Then run the user's configured local model in dry-run mode, compare decisions and count actual parsing/verification errors. Do not notify users during the evaluation.


## User-confirmed value dimension: enjoyable family opportunities

Do not equate value with risk avoidance or compulsory action. Discover local opportunities
for shared experiences (e.g. trial rail rides, holiday public activities, free/limited
reservations), subject to actual applicability and verified official details. Use NOTICE
for time-sensitive optional opportunities, DIGEST for ordinary verified activities, VERIFY
for incomplete information, and MERGE for identical announcements. A fresh booking round
or a real eligibility/window change may create a new notice. Typical alerts remain distinct.
A seven-day near-deadline promotion is a provisional prototype policy, not a confirmed user preference.
The railway-ticket tests are synthetic; no current availability has been established.
