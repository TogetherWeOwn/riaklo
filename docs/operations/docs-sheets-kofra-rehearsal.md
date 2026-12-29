# Docs and Sheets Kofra rehearsal

**NO-GO for the Kofra gate on 2026-12-05.** Both staging grants were missing at preflight. The 20 synthetic journeys stopped before deployment. This leaves the Kofra item open for milestone 3, with Docs first and Sheets second. The release PR must link [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) before either app processes live member data. [Prior beta rehearsal report PR](https://github.com/TogetherWeOwn/riaklo/pull/49)

## Preflight

| App | Main commit at preflight | Main CI | Completed journeys |
| --- | --- | --- | --- |
| Docs | `754caee134c3f3d6b771604852fcd46dffe09420` | [Passed](https://github.com/TogetherWeOwn/riaklo-docs/actions/runs/47513524361) | 0 of 10 |
| Sheets | `12e127bc9edecdb8be38b93d93801388176c4f9f` | [Passed](https://github.com/TogetherWeOwn/riaklo-sheets/actions/runs/47502146111) | 0 of 10 |

The earlier durability rehearsal emptied both Kofra prefixes, and the grants were retired. At this rehearsal’s preflight, the staging account’s Workers API returned HTTP 404 with code `10007` for both former secret holders, `ts-riaklo-docskofrakey-api` and `ts-riaklo-sheetskofrakey-api`, and the former `ts-riaklo-kofratest-s3` Worker. The old workers.dev S3 URL returned HTTP 404 with edge code `1042`. The preflight sent zero signed Kofra requests. Save p95, Kofra request counts, and bytes transferred and retained are unmeasured for both candidates. [Docs durability and cleanup](https://github.com/TogetherWeOwn/riaklo-docs/pull/7) · [Sheets durability and cleanup](https://github.com/TogetherWeOwn/riaklo-sheets/pull/9)

The rehearsal stopped before creating Workers, databases, test data, or secrets. Staging inventory found zero Workers and D1 databases for `ts-riaklo-docskofrarehearsal-`, `ts-riaklo-sheetskofrarehearsal-`, and `ts-riaklo-corekofrarehearsal-`.

## Replacement grants for Velmora

Provision two short-lived SigV4 grants in Riaklo’s Kofra staging customer tenant. Confirm the staging buckets below and supply the live workers.dev S3 endpoint, signing region, and expiry. Bind each key pair as `KOFRA_ACCESS_KEY_ID` and `KOFRA_SECRET_ACCESS_KEY` on its private API Worker.

| App | Staging bucket | Allowed key prefix | Private API Worker |
| --- | --- | --- | --- |
| Docs | `riaklo-docs-staging` | `lanes/docskofrarehearsal/docs/` | `ts-riaklo-docskofrarehearsal-api` |
| Sheets | `riaklo-sheets-staging` | `lanes/sheetskofrarehearsal/sheets/` | `ts-riaklo-sheetskofrarehearsal-api` |

Each grant needs `PutObject`, `GetObject`, and `DeleteObject` for keys in its prefix, plus `ListObjectsV2` on its bucket restricted to that prefix and nested prefixes. Deny peer-lane and out-of-scope access. Provide request counts by operation and bytes uploaded and downloaded for each lane so the run can reconcile Kofra usage with the save and purge evidence. Keep the grants active through final scoped LIST readback, then revoke them and verify revocation.

Rerun the ten journeys per app on the current main builds with production flags off. Check confirmed saves, reload, recovery after a failed commit following PUT, cross-member denials, export after plan loss, and scheduled purge. Record nearest-rank p95 from the save request to confirmation, then verify both prefixes are empty and sweep all rehearsal sites, data, and secrets.
