# Restore the core D1 database

D1 Time Travel restores a database in place and cancels in-flight queries.
Confirm the Cloudflare account and database UUID against the deployed
`ACCOUNTS_DB` binding. Check `version: production` in the Cloudflare API response
from `GET /accounts/{account_id}/d1/database/{database_id}` to confirm the
database uses the Time Travel storage backend.
[Cloudflare documents a 30-day restore window on Workers Paid and 7 days on Free.](https://developers.cloudflare.com/d1/reference/time-travel/)

## Recover from a bad write or migration

1. Record the incident, the affected stores and the last known good UTC timestamp.
   Follow the release gate for production. Put the affected API, app Workers,
   public file shares, support tools and service bindings behind maintenance
   responses before touching a database. Suspend background writers and
   scheduled jobs while collecting evidence and restoring. Drain writes and
   allow previously issued storage URLs to expire or invalidate them before
   starting recovery. Check that the normal readers cannot reach the isolated
   data. Drive's read-only switch still permits reads and exports.
2. While frozen, capture account closure evidence from the current Core primary
   into a restricted incident location outside the database being restored.
   Run the script from the newest release whose migrations the database has,
   even if the Worker was rolled back. Capture the current bookmark before
   restoring. Hold the original capture through any retries or rollback. The
   manifest contains opaque subjects and pending closure metadata. Store it
   encrypted with recovery evidence and share only counts in the incident record. If the current database is
   unavailable, obtain complete evidence from a trusted copy and reconcile
   deletions through the incident cutoff. Keep service closed if the record is
   incomplete.

   ```sh
   python3 scripts/reapply-erasures.py capture --source-db "$core_database_id" \
     --manifest "$incident_dir/core-closures.json"
   ```

   Before you restore Drive's library database, also capture its closure dates.
   Drive keeps repeat-infringer records for three years after an account
   closes. Once every app has confirmed a purge, Drive's database has the only
   copy of that date.

   ```sh
   python3 scripts/reapply-erasures.py capture-dates --source-db "$drive_database_id" \
     --core-manifest "$incident_dir/core-closures.json" --issuer "$core_issuer" \
     --manifest "$incident_dir/drive-dates.json"
   ```

   The command fails and writes `null` for each account whose date is in
   neither database. Do not restore Drive until you have replaced every `null`
   with a date from other evidence, such as an earlier capture. If Drive's
   database cannot be read, capture the dates from a trusted copy.

3. Restore the affected database or provider backup while access remains closed.
   Install the locked dependencies from `workers/api`. Use a Wrangler recovery
   config that binds the verified affected UUID under `database_binding`. Use
   the credential for that Cloudflare account.
   Save the previous bookmark returned by the restore.

   ```sh
   npx --no-install wrangler d1 time-travel info "$database_binding" --config "$recovery_config"
   npx --no-install wrangler d1 time-travel info "$database_binding" --config "$recovery_config" --timestamp "$last_good_utc"
   npx --no-install wrangler d1 time-travel restore "$database_binding" --config "$recovery_config" --bookmark "$recovery_bookmark"
   ```

4. Apply migrations from the release that captured the evidence, even if you
   recover to an older Worker. While scheduled jobs are still paused, replay
   Core evidence. For an app restore, point `--target-db` at
   the current Core database and pass each restored app's configured closure
   consumer ID as a separate `--consumer` option. Use the original issuer
   origin and the app's original account ID mapping. For a Core database
   restore, pass `--core-restored` so old sessions and sign-in flows are
   invalidated. If a necessary active account is absent, recover it from the
   trusted source before replaying its closure window.

   ```sh
   python3 scripts/reapply-erasures.py replay --source-db "$core_database_id" \
     --target-db "$recovery_core_database_id" --manifest "$incident_dir/core-closures.json" \
     --replay-receipt "$incident_dir/replay-receipt.json" --consumer "$restored_app_client"
   ```

   The replay deletes resurrected Core accounts through the same erasure
   trigger and cascades as the normal cleanup. It restores tombstones and
   reissues deliveries, including ones an app had already acknowledged. For
   active download windows it reissues the original deadline. It keeps any
   closure date found in the capture or in the target database. Core sends no
   `account_closed_at` for an account only if neither has the date. If you
   restored Drive, [add the missing dates](#add-a-missing-closure-date) from
   the evidence in step 2 before you let Drive poll. Preserve any
   app delivery still pending in the capture. The receipt binds the replay to
   the evidence, Core database and selected consumers. Use a fresh receipt
   path if you repeat the replay while service is frozen, and verify that
   receipt. If a window expires during recovery, let the Core scheduler finish
   its purge or replay again before verifying.
5. Keep member, public and staff reads isolated. Re-enable only the internal
   Core closure endpoints and schedulers needed by the restored apps. Drain
   app purges against their restored databases and original storage scope.
   Drive must confirm each affected entry and object are gone before it
   acknowledges. Docs and Sheets must finish their per-owner prefix sweeps,
   including obsolete versions and interrupted saves. For Mail-linked closure,
   reconcile the Mail session revocations and mailbox handling with the Mail
   operator. Run normal expiry for Drive Trash, support, moderation, invitations
   and incomplete uploads, Core support cases and audit entries, and any
   restored app's version expiry. Before opening reads, check for overdue rows
   and work still awaiting retries. A successful cron invocation alone is
   insufficient evidence.
6. Reconcile every separately completed deletion that a restored store could
   have undone, including item deletions, support and moderation erasures,
   expired or revoked shares and invite codes, and prior purges outside account
   closure. Derive a private receipt list from the authoritative deletion
   records through the freeze cutoff. Reapply deletions with the owning app's
   normal purge procedures, including storage deletion and references in other
   stores. For D1, verify the expected absences against the restored primary with
   one JSON manifest per restored database. Use the actual stable primary key
   columns. For example, a synthetic support case receipt is shaped like this.

   ```json
   {
     "target_database": "00000000-0000-0000-0000-000000000000",
     "deletions": [{"table": "support_cases", "key": {"id": "synthetic-case"}}]
   }
   ```

   ```sh
   python3 scripts/reapply-erasures.py verify-deleted --target-db "$database_id" \
     --manifest "$incident_dir/deleted-rows.json"
   python3 scripts/reapply-erasures.py verify --source-db "$core_database_id" \
     --target-db "$recovery_core_database_id" --manifest "$incident_dir/core-closures.json" \
     --replay-receipt "$incident_dir/replay-receipt.json" --consumer "$restored_app_client"
   ```

   Pass the same consumers and `--core-restored` option to verification that
   you used for replay. Check object absence via the customer storage credentials and verify there
   are no restored file references, readable shares or unprocessed purges.
   For a Core restore, verification also checks that no sessions or pending
   sign-in flows remain. Every outstanding delivery needs confirmation. If a
   consumer is paused, enable just its recovery processing while reads stay
   isolated. For a retired consumer, complete and document deletion in its
   former stores before acknowledging the delivery.
   Verify schema, foreign keys, surviving records and affected app reads at
   their normal access levels. Reconcile other changes since the bookmark
   such as external billing events separately. Record the restore bookmark,
   the evidence cutoff and aggregate checks before reopening. If a check fails
   or evidence is missing, keep access closed. Apply the same steps before
   serving from a rollback bookmark or another copy.

## Add a missing closure date

Core keeps sending a purge without a date until the app acknowledges it. Never
acknowledge the purge for the app, and never work out the date from the purge
time. Add the date only from evidence, such as Drive's records from before a
restore or the lifecycle service's record of the closure.

1. Use `drive-dates.json` from the restore, or write a restricted file in the
   same format. Dates are in Unix seconds.

   ```json
   {"dates": [{"account_id": "<64 hex characters>", "account_closed_at": 1798065227}]}
   ```

2. Add the dates to the pending closures in Core.

   ```sh
   python3 scripts/reapply-erasures.py reconcile-dates --target-db "$core_database_id" \
     --issuer "$core_issuer" --manifest "$incident_dir/drive-dates.json"
   ```

The command changes nothing if a date is missing, in the future, later than a
known purge time or different from a stored date. It keeps every closure ID and
pending delivery, and you can run it again. If a replay did not know the purge
time, the closure date replaces the placeholder. Drive then acknowledges the
purge on a later scheduled run. If no evidence exists, the purge stays pending.
If the restore brought back a record that Drive had already deleted at its
three-year limit, delete it again as in step 6 of the recovery.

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
then verify both changes. Capture closure evidence after an account is erased and its app deliveries
acknowledged. Restore to the bookmark and verify the erased account and prior
app data would reappear. Replay, wait for the real app acknowledgment, and
verify the re-erased rows and storage alongside surviving fingerprints and
schema. Include a separately deleted row whose verification fails before
re-deletion and passes afterward.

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
