# Restore the core D1 database

D1 Time Travel restores a database in place and cancels in-flight queries.
Confirm the Cloudflare account and database UUID against the deployed
`ACCOUNTS_DB` binding. Check `version: production` in the Cloudflare API response
from `GET /accounts/{account_id}/d1/database/{database_id}` to confirm the
database uses the Time Travel storage backend.
[Cloudflare documents a 30-day restore window on Workers Paid and 7 days on Free.](https://developers.cloudflare.com/d1/reference/time-travel/)

## Recover from a bad write or migration

1. Record when recovery starts and identify the last known good UTC timestamp.
   For production, follow the release gate. Put the API and dependent apps in
   maintenance mode or temporarily deploy versions without the affected D1
   binding. Remove the Core API Cron Trigger, pause any other jobs that write
   to this database, and let in-flight writes drain. Record the changes so they
   can be reversed after verification.
2. Resolve the recovery bookmark. Record the current bookmark before restoring
   so the operator can return to the pre-restore state if needed. Install the
   locked dependencies with `npm ci` from `workers/api` and run Wrangler there
   using the Cloudflare credentials for the affected account. Set `database_id`
   to the verified deployed UUID. The checked-in `ACCOUNTS_DB` entries have
   placeholder IDs for both environments.

   ```sh
   npx --no-install wrangler d1 info "$database_id" --config wrangler.toml
   npx --no-install wrangler d1 time-travel info "$database_id" --config wrangler.toml
   npx --no-install wrangler d1 time-travel info "$database_id" --config wrangler.toml --timestamp "$last_good_utc"
   npx --no-install wrangler d1 time-travel restore "$database_id" --config wrangler.toml --bookmark "$recovery_bookmark"
   ```

3. Save the previous bookmark returned by the restore. Read the primary and
   check migration state, foreign keys, table counts, and content hashes against
   a trusted baseline or recovery records. Check the Worker and affected app
   reads. Keep member records out of logs, exports, and incident evidence.
4. Before resuming writes, reconcile activity after the bookmark, including
   account erasures, session revocations, and external billing events. If the
   verification fails, keep writes paused and assess whether to restore the
   previous bookmark. Record the time when verification and service recovery
   finish.

## Rehearse on staging

Use a disposable `workers.dev` Worker and its own D1 database. Apply
`workers/api/migrations` before seeding a small synthetic fixture. Keep each
disposable cloud D1 at **5,000 written rows total or fewer**. Budget for
migrations and seeding together, including index and trigger writes. Size the
fixture locally before running it on cloud D1. Leave room for the rehearsal's
updates and cascades. Use the database's D1 analytics in the Cloudflare dashboard
to track cumulative writes from creation, including Wrangler migration runs.
For individual queries, use `rows_written` in the query response.

Record SQL counts and SHA-256 hashes of the complete rows in a stable order,
with a consistent encoding for every run. Capture a bookmark after seeding.
Apply a delete that cascades to dependent rows and an update on surviving rows,
then verify both changes. Restore to the bookmark and compare the full
fingerprints and schema with the baseline.

Run large fixtures and measure migration, seeding, and verification times in
local D1 with `wrangler d1 execute --local` or Miniflare. When cloud timing is
essential for assessing the one-day recovery target, measure Time Travel
through verification on one existing, already-seeded rehearsal database. The
same 5,000-write cap covers all runs on that database. Reuse its site key and
baseline bookmark, and finish the timing runs within its normal sweep window.
If no eligible database is available, record the local measurements and omit
cloud timing.

After the final run, clean up the disposable site from the repository root with
the staging credential and the exact site key (`ts-<project>-<key>`). Record
the deletion output and confirm both resources are absent.

```sh
python3 .github/scripts/test_site_sweep.py --project riaklo --workers-and-d1 \
  --only "$site_key" --apply --delete-site
```
