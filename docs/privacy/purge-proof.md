# Kofra purge proof

This is the evidence run for item 1 of the [go-live review](suite-golive-pack.md#decisions-and-evidence-needed-before-live-enablement). One command runs the current Core API, Drive, Docs and Sheets builds with two synthetic members, A and B. It shows the following:

- **Revision compaction** deletes Kofra objects for marked Docs and Sheets revisions only. Member B's revisions are untouched.
- **Incomplete uploads:** the Core multipart cron keeps a fresh upload in Drive's prefix. It aborts that upload once it is past the 36-hour limit.
- **Account erasure:** after member A's export window ends, Core deletes the account and sessions and keeps only the tombstone. Drive, Docs and Sheets each purge A's objects before they acknowledge the closure. Core then retires the closure.
- **Member prefixes:** every lane starts empty. After erasure, A's Docs and Sheets prefixes list zero keys, and each whole lane holds only B's unchanged objects.
- **Teardown:** the harness deletes everything left in the lanes, which is only the run's own data, and aborts any remaining Drive uploads. Every granted prefix then lists as empty.

The harness lives in [`scripts/purge-proof/`](../../scripts/purge-proof). It writes a redacted evidence file (mode 0600). The evidence holds artifact commits, the Kofra host, buckets and prefixes, counts and pass or fail for each step. It holds no subject, email, account ID, owner hash or credential, and the run fails if any of those would appear.

## How the run works

- **Workers:** `build.sh` builds Core from this checkout. It builds Drive, Docs and Sheets from fresh clones of each repo's `main` and records each commit and whether its checkout was clean. All app Workers run in Miniflare with local D1.
- **Kofra:** without a grant, a local Kofra stand-in enforces the documented grant: its own access key ID for each app, keys inside its prefix and multipart operations for Drive only. With a grant file, the same Workers sign their requests to the live Kofra customer endpoint.
- **Seeding:** Drive files upload through Drive's storage Worker, with matching library rows. One upload has a part in Kofra but no Drive record, as after a lost initiation reply. Docs and Sheets saves go through their API Workers. Member A saves 11 revisions in each app and member B saves 2.
- **Time shortcuts:**
  - The closure window is inserted with its 30-day deadline already past, as `request_closure` would leave it at day 30. `auth.test.mjs` covers the member-facing request.
  - The multipart cron runs once at the real time, then with a scheduled time 37 hours ahead. The cron judges age from Kofra's `Initiated` timestamp against the scheduled time, so this is the production decision.
  - Compaction waits out its real 126-second read grace.
- **Core:** with `--workers-dev`, the script deploys Core as a workers.dev test site, `ts-riaklo-purgeproof-api`, with its own D1 database. That site runs the erasure cron every minute and serves the closure feeds. A second Core instance runs locally for the multipart tick only. The script deletes the site through the test-site sweep afterwards.

## Run with the real grant

Ask Velmora for a short-lived SigV4 grant in Riaklo's Kofra staging customer tenant. It needs these three prefixes:

| App | Prefix | Operations |
| --- | --- | --- |
| Drive | `lanes/drivepurgeproof/` | PutObject, GetObject, HeadObject, DeleteObject, CreateMultipartUpload, UploadPart, CompleteMultipartUpload, AbortMultipartUpload, ListMultipartUploads, ListObjectsV2 |
| Docs | `lanes/docspurgeproof/docs/` | PutObject, GetObject, DeleteObject, ListObjectsV2 |
| Sheets | `lanes/sheetspurgeproof/sheets/` | PutObject, GetObject, DeleteObject, ListObjectsV2 |

The lanes must be new and empty, and their names must start with `drivepurgeproof`, `docspurgeproof` and `sheetspurgeproof`. The run refuses any other lane, and stops before seeding if a lane holds data. Versioning must never have been enabled on the buckets, because a plain listing does not show noncurrent versions. The prefix-scoped grant cannot read bucket versioning, so Velmora declares it in the grant file and the evidence records it as declared, not measured. List permissions must stay inside each prefix. Keep the grant active until the run finishes, then revoke it and confirm that LIST returns 403. The grant file uses the same fields as earlier Riaklo grants:

```
KOFRA_ENDPOINT=https://…
KOFRA_REGION=…
KOFRA_EXPIRES_AT=2026-…Z
KOFRA_BUCKET_VERSIONING=disabled
KOFRA_DRIVE_BUCKET=…   KOFRA_DRIVE_PREFIX=lanes/drivepurgeproof/
KOFRA_DRIVE_ACCESS_KEY_ID=…   KOFRA_DRIVE_SECRET_ACCESS_KEY=…
KOFRA_DOCS_BUCKET=…    KOFRA_DOCS_PREFIX=lanes/docspurgeproof/docs/
KOFRA_DOCS_ACCESS_KEY_ID=…    KOFRA_DOCS_SECRET_ACCESS_KEY=…
KOFRA_SHEETS_BUCKET=…  KOFRA_SHEETS_PREFIX=lanes/sheetspurgeproof/sheets/
KOFRA_SHEETS_ACCESS_KEY_ID=…  KOFRA_SHEETS_SECRET_ACCESS_KEY=…
```

From a clean checkout of `main`, with the GitHub CLI signed in, run:

```
bash scripts/purge-proof/prove.sh \
  --grant <grant.env> \
  --workers-dev <staging-cloudflare.env> \
  --evidence <evidence.json>
```

The Cloudflare file supplies `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN` for the staging account. The run takes about 3 minutes locally and up to 20 minutes with `--workers-dev`, because a newly deployed cron can take several minutes to start. It refuses a grant that expires within 45 minutes and exits 0 only if every check passes. Attach the evidence file to the queue row for the Privacy & Legal Officer. To rehearse without a grant, leave out `--grant`. To rehearse without Cloudflare, also leave out `--workers-dev`.

## Expected evidence

A passing file has `"result": "pass"`. Its `kofra.mode` is `grant`, `kofra.bucket_versioning_declared_by_grant` is `disabled`, `core.mode` is `workers.dev` and every artifact has `clean: true`. It contains these steps in order:

| Step | Expected values |
| --- | --- |
| `preflight_prefixes_empty` | Every lane has 0 objects and Drive has 0 incomplete uploads. |
| `member_data_seeded` | A: 2 Drive, 11 Docs, 11 Sheets objects. B: 2, 2, 2. One incomplete Drive upload. |
| `revision_compaction` | Docs and Sheets each mark some of A's older revisions (3 each in the rehearsals). The 7 most recent and the hourly and daily representatives stay. A's object count drops by exactly the marked number. B is unchanged. |
| `incomplete_upload_cleanup` | `after_current_tick: 1`, `after_tick_at_plus_37h: 0` |
| `core_account_erased` | A: `account 0, sessions 0, tombstone 1, closures 1, pending_deliveries 3`. B keeps its account. |
| `member_prefixes_empty_after_erasure` | A: 0 objects in each app, 0 incomplete uploads and `lane_keys_not_member_B` 0 in every lane. A has 0 rows in Drive's member tables and in the Docs and Sheets document, version, admission and erasure tables. Drive keeps its closure marker. Core reports `closures 0, pending_deliveries 0`. B is unchanged. |
| `teardown_prefixes_empty` | Every prefix has 0 objects and Drive has 0 incomplete uploads. |

## Recorded runs

| Date | Kofra | Core | Result |
| --- | --- | --- | --- |
| 2026-12-05 | Local stand-in | Local | Pass |
| 2026-12-05 | Local stand-in | workers.dev `ts-riaklo-purgeproof-api`, deleted with its D1 after the run | Pass |
| 2026-12-05 | Local stand-in enforcing the per-app grant, after review fixes | Local | Pass |
| 2026-12-05 | Same, after review fixes | workers.dev, deleted with its D1 after the run | Pass. An earlier attempt failed on a transient network error to workers.dev, so the relay now retries. |
