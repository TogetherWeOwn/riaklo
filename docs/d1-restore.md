# Restore the core D1 database

D1 Time Travel restores a database in place and cancels in-flight queries.
Confirm the Cloudflare account and database UUID against the deployed
`ACCOUNTS_DB` binding. Check that `wrangler d1 info` reports
`version: production`, which identifies the D1 storage backend.
[Cloudflare documents a 30-day restore window on Workers Paid and 7 days on Free.](https://developers.cloudflare.com/d1/reference/time-travel/)

## Recover from a bad write or migration

1. Record when recovery starts and identify the last known good UTC timestamp.
   Use the pinned Wrangler from `workers/api` and an explicit config for the
   affected database. For production, follow the release gate and pause writes
   from the API, dependent apps, and scheduled jobs before restoring.
2. Resolve the recovery bookmark. Record the current bookmark before restoring
   so the operator can return to the pre-restore state if needed.

   ```sh
   npx --no-install wrangler d1 time-travel info ACCOUNTS_DB --config "$restore_config"
   npx --no-install wrangler d1 time-travel info ACCOUNTS_DB --config "$restore_config" --timestamp "$last_good_utc"
   npx --no-install wrangler d1 time-travel restore ACCOUNTS_DB --config "$restore_config" --bookmark "$recovery_bookmark"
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
`workers/api/migrations` and seed synthetic accounts and related rows at the
scale you intend to verify. Record SQL counts and SHA-256 hashes of the complete
rows in a stable order, with a consistent encoding for every run. Capture a
bookmark after seeding. Apply a delete that cascades to dependent rows and an
update on surviving rows, then verify both changes. Restore to the bookmark
and compare the full fingerprints and schema with the baseline. Time each
step and measure restore through verification against the one-day target.

From the repository root, use the staging credential and the exact site key
(`ts-<project>-<key>`). Record the deletion output and confirm both resources
are absent.

```sh
python3 .github/scripts/test_site_sweep.py --project riaklo --workers-and-d1 \
  --only "$site_key" --apply --delete-site
```
