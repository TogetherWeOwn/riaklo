# Weekly record and readout

The Drive beta plan asks for one weekly record of activation, sign-in success, transfer success, errors by route, upgrade conversion and support response. The core keeps it as aggregate counters and renders a plain-text readout with no AI step. Everything is dormant until `WEEKLY_RECORD_ENABLED` is `true`. The checked-in configurations leave it unset. The release preflight (`release_preflight.py`) refuses a production `true` without a flag-specific approval for the exact commit.

## What is stored

`weekly_counters` in `ACCOUNTS_DB` holds `(week, metric, dimension, count)`. Weeks are Monday to Sunday in UTC and keyed by their Monday (`2026-11-30`). The metric list is closed in `suite_core::weekly::Metric` and again in the table's `CHECK`. A dimension is empty, a route label from the API's fixed allowlist (`/:other` for anything else), or a support age bucket. No row carries a member, session, file, address or request identifier.

`weekly_once` guards the two upgrade counters against retries. Its key is a SHA-256 digest of the metric and the checkout ID, so it cannot be traced to an account. The scheduled job deletes keys older than 14 days. `weekly_readouts` holds one frozen text per week.

| Measure | Counters | Source |
|---|---|---|
| Activation | `account_created`, `first_upload` | Sign-ups are counted from `accounts` when the week closes, so erasure after that point does not change the frozen text. `first_upload` comes from the app over the ingest API. |
| Sign-in success | `signin_succeeded`, `signin_failed` | The two verification routes, `/signin/confirm` and `/passkeys/authenticate/verify`. Rate-limited requests never reach them and are not counted. |
| Transfer success | `transfer_succeeded`, `transfer_failed` | Apps, over the ingest API. Count only non-cancelled attempts. The readout compares them with the beta gate of 99% over at least 200 attempts. |
| Errors by route | `error_client`, `error_server` | Every API response. 5xx counts on every route. 4xx counts on allowlisted routes and skips 404 and 429. The weekly routes do not count themselves. |
| Upgrade conversion | `upgrade_started`, `upgrade_completed` | Billing: one count per checkout when its Stripe session attaches, and one when the paid webhook fulfils it. |
| Support response | `support_received`, `support_resolved` with `le4h`, `le24h`, `le72h` or `gt72h` | Ingest API. The support case record has no receipt timestamp, and replies go out from the mailbox, so the core cannot measure first response itself. A caller reports the age bucket of a resolved report. The bucket is closure age in clock hours, which is a proxy for first response. |

Request and CPU consumption, D1 rows, KV operations and Kofra GB stay in the [weekly cost report](cost-report.md). The readout counts errors but computes no error rate, because request totals come from Cloudflare analytics.

## Recording and reading

Recording never changes a response. Counter writes run after the response or swallow their errors. Each error response costs one D1 row write while the record is on, so check D1 rows written in the cost report after enabling.

- `POST /weekly/v1/events` with `Authorization: Bearer <WEEKLY_INGEST_TOKEN>` and `{"metric": "transfer_succeeded"}` records one event. Only `first_upload`, `transfer_succeeded`, `transfer_failed`, `support_received` and `support_resolved` are accepted. `support_resolved` needs `"dimension": "le4h"` (or another bucket). Any other field or value returns 400. Success returns 204.
- `GET /weekly/v1/readout?week=YYYY-MM-DD` with `Authorization: Bearer <WEEKLY_READOUT_TOKEN>` returns the text. Without `week` it returns the previous week. A closed week returns the frozen text, and an open or unclosed week renders the counters so far.
- With `WEEKLY_READOUT_CRON` set to a cron expression that the Worker also lists under its triggers, that tick closes the previous week: it snapshots sign-ups, stores the readout once, writes it to Workers Logs, and prunes retry keys. A rerun leaves the first text unchanged. Suggested production value: `30 6 * * 1`.

Both tokens are Worker secrets of at least 32 characters. Keep them separate. A missing or short secret returns 503.

## Test and release

`node --test workers/api/tests/weekly-store.test.mjs` checks the SQL against the real migrations. `smoke_weekly_readout.py local` runs a local Worker with a fixture week (three synthetic accounts and known counters), exercises ingest and read authorization, runs the scheduled tick twice and compares the frozen text with the expected fixture. `smoke_weekly_readout.py hosted`, run by the **Weekly record test site** workflow after a successful main CI run, does the same on `ts-riaklo-weeklyreadout-api` and its own D1 database with the real Cloudflare scheduler, then deletes both. Every fixture is synthetic.

Before any live enablement, the release PR links [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) for the counters and the support-age reporting, and the release goes through the shared gate. The apps then send their events: Drive transfers and first uploads, and the support intake once it records receipt time.
