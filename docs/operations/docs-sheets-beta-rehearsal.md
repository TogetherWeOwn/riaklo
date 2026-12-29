# Docs and Sheets member beta rehearsal

**Release decision — NO-GO for member admission.** The synthetic cohort exercised the shared-account journey on disposable workers.dev sites. Storage calls used the pinned shared S3 client against a lane-local S3 fixture. The baseline Docs build failed the cross-member 403 check; Docs PR #26 fixed it on its reviewed head, but the merged Docs build has not been re-run. Member admission still requires that re-run and save, export and purge proof with a scoped Kofra customer grant on the current builds. The release PR must link [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) before either app processes live member data.

## Candidates

The rehearsal pinned the three main commits at the start. It deployed the CI artifacts, stamped the web builds, and read back private ingress on the two storage Workers. All public test endpoints were on the staging account’s workers.dev suffix. Production flags and owner-domain routing were untouched.

| Component | Commit | Artifact |
| --- | --- | --- |
| Core issuer | `a3526ecf1956c127206e440ab3b76a0aa97cae4b` | [Main CI 47493617246](https://github.com/TogetherWeOwn/riaklo/actions/runs/47493617246) |
| Docs | `d902015ce80ecd662b0eaeb65da145d7b816c53b` | [Main CI 47493327938](https://github.com/TogetherWeOwn/riaklo-docs/actions/runs/47493327938) |
| Sheets | `d9bc62787134b693f23b7bc36a07d4b418b0cfc7` | [Main CI 47493992184](https://github.com/TogetherWeOwn/riaklo-sheets/actions/runs/47493992184) |

## Journey

Fifteen distinct synthetic accounts supplied ten members per app. Five bought the suite bundle, five bought Docs alone, and five bought Sheets alone. Setup inserted an initial synthetic account and session to register a browser passkey. The rehearsal removed that session and used the passkey for a fresh Core sign-in and the app’s OIDC callback. Stripe Checkout ran in the sandbox with test cards. Application saves used the native editor form and checked the subsequent HTML and export bodies.

| Gate | Hosted evidence |
| --- | --- |
| Sign-in and entitlement | 15/15 passkey sign-ins and real Stripe sandbox checkouts. App editing and export were denied before purchase. Checkout granted only the purchased apps and their account-wide storage entitlement. |
| Save and reload | 10/10 Docs and 10/10 Sheets journeys created and edited a file. Reload returned the confirmed revision and content. Sheets fixtures included a formula. |
| Interrupted write | 20/20 retained the last confirmed revision and export hashes. An isolated D1 trigger aborted the head update after a successful immutable PUT. Each failed save returned an error with a request ID and left one extra fixture object for the purge to reclaim. |
| Cross-member access | Sheets returned 403 for all ten foreign IDs. Baseline Docs returned 404 for all ten foreign IDs, the same status as a missing ID, and failed the requested 403 gate. Foreign reads, saves and exports preserved the owner's revision and content in both apps. |
| Export | All ten Docs members downloaded Markdown, HTML and plain text. All ten Sheets members downloaded CSV. The driver checked attachment headers, expected content and hashes across lifecycle transitions. |
| Plan loss | All five bundle members downgraded through Stripe to Drive. All ten standalone members cancelled in Stripe. Both apps refused new edits and still exported the confirmed content. |
| Account closure | All 15 accounts opened the normal 30-day export window. The first export check returned 401 (`bdbeddaa-7654-4307-b5ee-1f2013ef9d07`) after the original app grant had aged past its five-minute lifetime. The retry seeded fresh Core sessions for the synthetic cohort and used the normal app OIDC callbacks. The original closing account and the remaining 14 then exported successfully with fresh app grants. Moving each synthetic deadline into the past returned 401 for exports. |

## Performance

Nearest-rank p95 for the optimized native fixtures met each budget. The three Docs export formats were timed separately. The larger fixtures ran locally.

| Workload | Samples | p95 | Budget |
| --- | ---: | ---: | ---: |
| Docs 1 MB edit and tree refresh | 40 | 8.58 ms | 50 ms |
| Docs 1 MB Markdown / HTML / text export | 25 per format | 8.37 / 14.13 / 7.56 ms | 100 ms per format |
| Sheets 10,000-cell recalculation | 40 | 25.78 ms | 100 ms |
| Sheets 10,000-row CSV import | 100 | 1.15 ms | 100 ms |

The hosted fixture wall times below describe successful HTTP calls during the 2026-12-05 rehearsal. Save ends at the confirmation redirect. Export ends at receipt of the response. The live gate still needs provider-backed save and export timing, and this run checked RUM markup only. [Milestone 3 durability baselines for Docs](https://github.com/TogetherWeOwn/riaklo-docs/pull/7) · [Sheets](https://github.com/TogetherWeOwn/riaklo-sheets/pull/9)

| App | Open p95 (n) | Save p95 (n) | Export p95 (n) |
| --- | ---: | ---: | ---: |
| Docs | 178.2 ms (20) | 308.5 ms (20) | 223.8 ms (180) |
| Sheets | 219.1 ms (20) | 311.6 ms (20) | 222.7 ms (120) |

## Scheduled purge

The Core scheduler closed all 15 accounts. Both app schedulers acknowledged all 20 deliveries. Final D1 readback found zero pending deliveries, zero documents or sheets, zero retained versions, zero erasure jobs and zero stored objects. This includes the bodies left by interrupted saves. The first purge attempts exposed a missing `ETag` field in the rehearsal S3 fixture's LIST response. After the field was added to the fixture, scheduled retries cleared the same records with the original Core and app artifacts.

## Observability

The HTML checks verified the shared staging RUM beacon and token on the sampled Core and app pages, including error pages. The cohort asserted that the `X-Request-Id` header matched the visible reference on 280 error responses, plus the 401 on the first closure-window attempt. For example, the interrupted Docs save returned 503 with `a75344c0-2a62-4d93-b3bb-7ed147dce0fe`, and the denied Sheets CSV export returned 403 with `2ac7ec73-cbcf-4e5b-b609-e1e0ca6c214a`.

Logs and Traces were enabled on all seven Workers. Records were queried for five of them: Cloudflare returned log and span records for Core and both apps' web and API Workers. The two S3 fixture Workers were not queried. The sanitized log sample contained no synthetic email or document markers. The successful account purge batches logged request IDs `c46f3685-8235-4c92-8309-d93175ebaa8e` (Docs) and `74872d8a-00ac-4f3e-9f41-4c5606adf7f4` (Sheets). Cloudflare capped some query results at 100 events.

## Permission fix

Docs PR #26 maps foreign, missing, malformed and repeated explicit document IDs to HTTP 403 at the web layer. The private Worker still scopes document lookup to the verified member. The exact reviewed artifact `b2c40514f6750e6a2e536ebf4886430d8ba85425` ran on the Docs test site. Two additional synthetic members with projected entitlements exercised open, save, import, delete and all three export formats. All 28 cases returned 403 with a visible request ID, a matching denial message per operation and no owner content. The owner's confirmed content survived. A browser save showed confirmation, then reloaded the edited Markdown. Both candidate documents were deleted and the fixture counts returned to zero. The PR passed T1 review and green CI, and merged as `c31b89000cbf7c07ce1025ec356a265f23cad43e`. [Docs PR #26](https://github.com/TogetherWeOwn/riaklo-docs/pull/26) · [Candidate CI](https://github.com/TogetherWeOwn/riaklo-docs/actions/runs/47495572123)

Main advanced during the rehearsal. Core #48 documented the D1 cap. Sheets #22 added test coverage, and Docs #24 and Sheets #25 added dormant reliability-watch code. The journey evidence applies to the listed artifacts and the separate Docs fix build. [Core #48](https://github.com/TogetherWeOwn/riaklo/pull/48) · [Sheets #22](https://github.com/TogetherWeOwn/riaklo-sheets/pull/22) · [Docs #24](https://github.com/TogetherWeOwn/riaklo-docs/pull/24) · [Sheets #25](https://github.com/TogetherWeOwn/riaklo-sheets/pull/25)

## Cloud D1 and teardown

Cloudflare D1 analytics queried through 08:09 UTC on 2026-12-05 reported the following rows written. The cap was 5,000 rows written per database. The largest count was 3,069. [Rehearsal cap](d1-restore.md)

| Database | Rows written |
| --- | ---: |
| Core accounts | 3,069 |
| Docs metadata | 501 |
| Sheets metadata | 436 |
| Docs S3 fixture | 101 |
| Sheets S3 fixture | 93 |

Teardown removed seven Workers and five D1 databases. The Workers' temporary secrets disappeared with them. An independent inventory found zero matching Workers, D1 databases, R2 buckets, KV namespaces, queues, Hyperdrive configurations, custom domains or Web Analytics registrations. The shared staging registration remained present. Fixture objects used the disposable D1 databases. No Kofra bucket or prefix was provisioned during this rehearsal.

Stripe sandbox readback showed 16 completed and two expired Checkout sessions, 16 deleted test customers, 18 inactive generated prices, three inactive Checkout products and zero rehearsal webhooks. One unused trial product was deleted. The existing Core Bundles sandbox downgrade product and price were returned to their archived state. Stripe retains the completed sandbox Checkout records.

## Launch gate

Re-run the cross-member 403 check on the merged Docs build `c31b89000cbf7c07ce1025ec356a265f23cad43e` or later. Run the current release builds against fresh lane-scoped Kofra customer grants and verify provider-backed save, export and purge, including latency and empty prefix readback. The 05:51 UTC smoke-level prod rehearsal (no member journeys; production flags stayed off) and earlier Kofra durability evidence cover different candidates. Going live also requires [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement).
