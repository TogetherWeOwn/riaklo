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
   encrypted with recovery evidence and share only counts in the incident
   record. If the current database is unavailable, obtain complete evidence
   from a trusted copy and reconcile deletions through the incident cutoff.
   Keep service closed if the record is incomplete. Before you capture,
   [confirm the Core issuer](#confirm-the-core-issuer).

   ```sh
   python3 scripts/reapply-erasures.py capture --source-db "$core_database_id" \
     --manifest "$incident_dir/core-closures.json"
   ```

   Before you restore Drive's library database, also capture its closure dates.
   Drive keeps repeat-infringer records for three years after an account
   closes. Once every app has confirmed a purge, Drive's database has the only
   copy of that date. First
   [compare Drive's closed accounts](#compare-drives-closed-accounts) with the
   Core capture.

   ```sh
   python3 scripts/reapply-erasures.py capture-dates --source-db "$drive_database_id" \
     --core-manifest "$incident_dir/core-closures.json" --issuer "$core_issuer" \
     --manifest "$incident_dir/drive-dates.json"
   ```

   The command fails and writes `null` for each account whose date is in
   neither database. Do not restore Drive until you have replaced every `null`
   with a date from other evidence, such as an earlier capture. If Drive's
   database cannot be read, capture the dates from a trusted copy.

   `0 missing` does not prove that the issuer is right. With a wrong issuer and
   no dated record in Drive, the command also succeeds with `0 missing`.
   Immediately before you restore Drive, repeat both issuer checks. Also
   [list open windows with no date](#find-open-windows-with-no-date).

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

4. Set the databases that will serve the apps after recovery. Every later step
   uses these IDs. Only `--source-db` still names the captured database.

   | Recovery | `recovery_core_database_id` |
   | --- | --- |
   | Core restored into a separate copy | the ID of the copy |
   | Core restored in place, or only an app restored | the same ID as `$core_database_id` |

   Set `recovery_drive_database_id` the same way from `$drive_database_id`.

   Apply migrations from the release that captured the evidence, even if you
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
   closure date found in the capture or in the target database. If the dates
   disagree, replay stops before writing. Reconcile both against the original
   closure evidence, correct the wrong source, and recapture if needed. Never
   choose a date just because it is earlier. Core sends no
   `account_closed_at` for an account only if neither has the date. If you
   restored Drive, [add the missing dates](#add-a-missing-closure-date) from
   the evidence in step 2 before you let Drive poll. Windows that are still
   open need a [second pass](#date-a-window-after-it-ends). Preserve any app
   delivery still pending in the capture. The receipt binds the replay to
   the evidence, Core database and selected consumers. Use a fresh receipt
   path if you repeat the replay while service is frozen, and verify that
   receipt. If a window expires during recovery, let the Core scheduler finish
   its purge or replay again before verifying.
5. Keep member, public and staff reads isolated. Re-enable only the internal
   Core closure endpoints and schedulers needed by the restored apps. First
   check that the deployed `ACCOUNTS_DB` is `$recovery_core_database_id` and
   `DRIVE_LIBRARY` is `$recovery_drive_database_id`. Drain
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

## Confirm the Core issuer

Drive's account IDs are hashes of the Core issuer and the account's subject. A
wrong issuer matches no account, so the date commands skip every closure.

The deployed Workers are the authority for the issuer. The production
`wrangler.toml` does not set it. Read both Workers before you put maintenance
versions in front of them. If a maintenance version is already deployed, read
the bindings of the version it replaced.

```sh
for worker in riaklo-core-api riaklo-drive-web; do
  curl -fsS -H "Authorization: Bearer $CLOUDFLARE_API_TOKEN" \
    "https://api.cloudflare.com/client/v4/accounts/$CLOUDFLARE_ACCOUNT_ID/workers/scripts/$worker/settings" |
    jq -c '.result.bindings[] | select(.name | IN("AUTH_ISSUER", "ACCOUNTS_DB", "DRIVE_CORE_ISSUER", "DRIVE_LIBRARY"))
      | {name, value: (.text // .database_id // .id)}'
done
```

Continue only if all of these are true.

- `AUTH_ISSUER` and `DRIVE_CORE_ISSUER` are present and exactly equal.
- `ACCOUNTS_DB` is `$core_database_id` and `DRIVE_LIBRARY` is
  `$drive_database_id`.

Set `core_issuer` to that value and save it with the recovery evidence. Use the
saved value for every later command. Do not type it again from memory or take it
from a preview or staging configuration.

### Compare Drive's closed accounts

Drive records every closure Core sends, with or without a date. Those accounts
must appear in the Core capture under the same IDs. Run this from the repository
root after `capture` and before `capture-dates`.

```sh
python3 - "$drive_database_id" "$core_issuer" "$incident_dir/core-closures.json" <<'PY'
import json, runpy, sys, types
database, issuer, manifest = sys.argv[1:]
script = types.SimpleNamespace(**runpy.run_path("scripts/reapply-erasures.py"))
with open(manifest) as stream:
    core = {script.account_id(issuer, row["sub"]) for row in json.load(stream)["closures"]}
drive = [row["account_id"] for row in script.D1(database).query("SELECT account_id FROM drive_closures")]
unmatched = [account for account in drive if account not in core]
print(f"{len(drive) - len(unmatched)} of {len(drive)} accounts closed in Drive are in the Core capture.")
print(*unmatched, sep="\n")
PY
```

- **All match, and there is at least one:** the issuer fits the capture.
- **None match:** the issuer or the Core database is wrong.
- **Some match:** find the reason for each ID it prints. A member may have closed
  Drive alone before Core handled closures, and is still active in Core. An
  account may also date from an earlier issuer, or the capture may be incomplete.
- **Drive has no closed accounts:** this check proves nothing. Rely on the
  Worker settings, and read them again before you restore.

If the settings differ, a value is unavailable or an ID stays unexplained, do not
restore Drive. Keep access closed, correct the issuer or database, and capture
again to new file paths. The script never overwrites evidence. Then repeat both
checks.

## Add a missing closure date

Core keeps sending a purge without a date until the app acknowledges it. Never
acknowledge the purge for the app, and never work out the date from the purge
time. Add the date only from evidence, such as Drive's records from before a
restore or the lifecycle service's record of the closure.

### Choose the databases

After a replay, dates belong in the replay target. Adding them to the captured
original reports success but does not help Drive. Run exactly one of these
blocks from the repository root, and run it again in every new shell.

**No replay has run.** Use this for normal operation and before a restore.

```sh
closure_core_id="$core_database_id"
closure_drive_id="$drive_database_id"
window_list="$incident_dir/undated-windows.json"
```

**A replay has run,** into a separate copy or into the same database. The receipt
names the target. If several replays ran, use the receipt you verify.

```sh
closure_core_id="$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["target_database"])' \
  "$incident_dir/replay-receipt.json")"
closure_drive_id="$recovery_drive_database_id"
window_list="$incident_dir/undated-windows-after-replay.json"
if [ "$closure_core_id" != "$recovery_core_database_id" ]; then
  echo "Stop. The receipt does not name the recovery database." >&2
  closure_core_id=
fi
```

Then define this helper for the SQL checks. Its first argument is the database.

```sh
d1_sql() {
  python3 - "$@" <<'PY'
import json, runpy, sys, uuid
D1 = runpy.run_path("scripts/reapply-erasures.py")["D1"]
for row in D1(str(uuid.UUID(sys.argv[1]))).query(*sys.argv[2:]):
    print(json.dumps(row))
PY
}
```

### Add the dates to pending purges

1. Use `drive-dates.json` from the restore, or write a restricted file in the
   same format. Dates are in Unix seconds.

   ```json
   {"dates": [{"account_id": "<64 hex characters>", "account_closed_at": 1798065227}]}
   ```

2. Add the dates to the pending closures in Core. Use the issuer you
   [confirmed](#confirm-the-core-issuer) and saved before the capture.

   ```sh
   python3 scripts/reapply-erasures.py reconcile-dates --target-db "$closure_core_id" \
     --issuer "$core_issuer" --manifest "$incident_dir/drive-dates.json"
   ```

The command changes nothing if a date is missing, in the future, later than a
known purge time or different from a stored date. It keeps every closure ID and
pending delivery, and you can run it again. If a replay did not know the purge
time, the closure date replaces the placeholder. Drive then acknowledges the
purge on a later scheduled run. If no evidence exists, the purge stays pending.
If the restore brought back a record that Drive had already deleted at its
three-year limit, delete it again as in step 6 of the recovery.

Check the counts it prints. `Dated 0` is normal when you repeat a run. On a first
run with evidence for a pending closure, it means the issuer, database or
evidence is wrong. The command still exits 0. List the purges that remain
undated and account for each one before you continue.

```sh
d1_sql "$closure_core_id" "SELECT id, sub FROM account_closures WHERE account_closed_at IS NULL"
```

### Find open windows with no date

`reconcile-dates` only changes purges. It ignores evidence for a download window
that is still open, and its counts leave the window out. A window that opened
before migration `0014` can have no date. List these windows before a restore,
and again after a replay with the databases for that case.

```sh
python3 - "$closure_core_id" "$core_issuer" "$window_list" <<'PY'
import pathlib, runpy, sys, types
database, issuer, output = sys.argv[1:]
script = types.SimpleNamespace(**runpy.run_path("scripts/reapply-erasures.py"))
windows = script.D1(database).query(
    "SELECT id, sub, delete_after FROM account_closure_windows WHERE account_closed_at IS NULL ORDER BY delete_after")
for window in windows:
    window["account_id"] = script.account_id(issuer, window.pop("sub"))
script.write_private(pathlib.Path(output), windows)
print(f"{len(windows)} open windows have no closure date.")
PY
```

For each window, find evidence of the date and add it to the evidence file under
its `account_id`. Do not subtract 30 days from `delete_after`. Keep both files
encrypted in the restricted incident location until Drive acknowledges the
purge. In the incident record, note only the count, the latest `delete_after`
and who will do the second pass. Keep the incident open until then.

### Date a window after it ends

This can be weeks after the restore. [Choose the databases](#choose-the-databases)
again, and check that the deployed `ACCOUNTS_DB` is still `$closure_core_id`. Set
`closure_id`, `account_id` and `closed_at` from the window list and the evidence.

1. Wait until `delete_after` has passed and the Core scheduler has run. It runs
   every five minutes and turns up to 50 windows into purges each time. Check
   that the window's ID has moved to `account_closures`.

   ```sh
   d1_sql "$closure_core_id" "
     SELECT 'window' AS phase, id, account_closed_at, NULL AS client_id
       FROM account_closure_windows WHERE id = ?1
     UNION ALL
     SELECT 'purge', c.id, c.account_closed_at, d.client_id FROM account_closures c
       LEFT JOIN account_closure_deliveries d ON d.closure_id = c.id WHERE c.id = ?1" "$closure_id"
   ```

2. Run the same `reconcile-dates` command again with the saved issuer and
   evidence. Repeat the
   query and check that the purge has the date from the evidence. If Drive polls
   first, it keeps the purge pending as long as it holds an undated record.
3. After Drive's next scheduled run, repeat the query. Drive has acknowledged
   the purge when no `window` row and no row with Drive's client ID remains.
   The purge row itself disappears once every app has acknowledged it.
4. In Drive's database, check that no record for the account lacks the date. The
   count must be 0.

   ```sh
   d1_sql "$closure_drive_id" "SELECT count(*) AS wrong FROM drive_repeat_infringements
     WHERE account_id = ?1 AND account_closed_at IS NOT CAST(?2 AS INTEGER)" "$account_id" "$closed_at"
   ```

5. After a restore, repeat the original verification command with
   `verify-closures` in place of `verify`. Keep the same manifest, receipt
   and flags. It must exit 0. This checks closures and acknowledgements after
   sign-in resumes. It skips the global session and sign-in flow checks, so
   always run the full `verify` before reopening service.

Declare the purge complete only after all of these checks pass. A `verify` that
passed while the window was open does not count. If there is no evidence for the
date, leave the purge pending and the incident open.

## Correct a wrong closure date

Use this when evidence shows that a stored date is wrong, such as an incorrect
date from the lifecycle service. A date that is too early makes Drive delete
repeat-infringer records too early, so stop Drive's scheduled runs first. Sending
the closure again and `reconcile-dates` both leave a stored date as it is.

1. [Choose the databases](#choose-the-databases). Set `account_id`, `wrong_date`
   and `right_date` from the evidence. If the purge is still pending in Core, set
   `closure_id` and correct Core first. The database refuses a date after the
   purge time.

   ```sh
   d1_sql "$closure_core_id" "UPDATE account_closures SET account_closed_at = CAST(?3 AS INTEGER)
     WHERE id = ?1 AND account_closed_at = CAST(?2 AS INTEGER) RETURNING id" "$closure_id" "$wrong_date" "$right_date"
   ```

   If the saved replay evidence shows Core reconstructed this purge from
   an erased account with no known purge time, the closure date also supplied
   the placeholder purge time. Confirm the ID matches the recovery script's
   `purge_id(sub)` and the original replay had no stored purge or window.
   Only in that case, use this command **instead** of the update above.
   Equal timestamps alone do not prove reconstruction.

   ```sh
   d1_sql "$closure_core_id" "UPDATE account_closures SET account_closed_at = CAST(?3 AS INTEGER),
     closed_at = CAST(?3 AS INTEGER)
     WHERE id = ?1 AND account_closed_at = CAST(?2 AS INTEGER) AND closed_at = account_closed_at
     RETURNING id" "$closure_id" "$wrong_date" "$right_date"
   ```

2. Correct Drive's records. This also applies after Core has finished the purge.

   ```sh
   d1_sql "$closure_drive_id" "UPDATE drive_repeat_infringements SET account_closed_at = CAST(?3 AS INTEGER)
     WHERE account_id = ?1 AND account_closed_at = CAST(?2 AS INTEGER) RETURNING account_id" \
     "$account_id" "$wrong_date" "$right_date"
   ```

Each command prints one line for each row it changed. If Drive has already
deleted a record, recover it from a trusted copy before you resume its runs.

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
