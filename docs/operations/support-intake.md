# Support reports

Docs and Sheets link to the public core form at `/support/report`. The user copies the request ID shown with the error. The form accepts a reply email address, request ID, incident time in UTC, and a description of up to 500 characters. Case records live in a dedicated D1 database. The scheduled Worker emails a generic queue notice to the existing support mailbox. Staff use that mailbox for replies and the privacy mailbox for verified data requests.

## Staff operations

Send a JSON POST to `/support/staff/cases` through the staff-only Cloudflare Access application. Use your individual staff identity. Keep request bodies in a protected file or approved staff tool. Keep the case ID, selectors and reports out of URLs, shell history, chat, shared files and email subjects. Give the Privacy & Legal Officer control over requests that require identity verification, legal holds or exceptions.

| Action | JSON body | Procedure |
|---|---|---|
| Find | `{"operation":"find","query":"…"}` | Search by exact reply address, diagnostic request ID, or case ID. Omit `query` to see open cases. Each page has up to 100 records. For another page, pass the response's `nextAfter` as `after` in the triaged open queue. For exact searches and the queue with triage disabled, reuse the query with `after` set to the last returned case ID. |
| Export | `{"operation":"export","id":"…"}` | Verify the requester through the privacy mailbox. Find their reports, check the reply address on each case and export each matching case. Use the approved privacy delivery route and remove any temporary copies after delivery. |
| Close | `{"operation":"close","id":"…"}` | Close the case when follow-up is complete. A second close leaves the first deadline in place. |
| Delete | `{"operation":"delete","id":"…"}` | After verification and approval through the privacy mailbox, delete each matching case and confirm the search is empty. Follow the mailbox retention and deletion process for any correspondence created during follow-up. |

Every successful operation records the Access subject, UTC time, action, case ID and result count. Empty searches are audited too. Case reads and their audit writes share a D1 transaction. Restrict D1 dashboard and break-glass access to designated database operators. Use the audited endpoint for routine access.

The close operation sets the purge date three calendar years after closure in UTC, using February 28 when the anniversary year has no February 29. Expired cases disappear from staff results immediately. The scheduled Worker deletes expired cases and access logs older than three years. Keep the schedule running if intake is disabled. Apply outstanding deletion requests and run expiry maintenance before reopening any restored database to staff. Before live intake, include proof of the D1 Time Travel and mailbox retention periods in the [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement).

Review the open queue daily and close resolved, abandoned and spam reports. The intake uses a Cloudflare rate-limit binding keyed by connecting IP. The Worker stores no IP address in the case database or access log.

## Triage and acknowledgement

With `SUPPORT_TRIAGE_ENABLED=true`, the form shows the submitted diagnostic request ID and a first-reply target of four business hours after D1 saves the case. Staff replies go to the supplied email address. The acknowledgement is rendered in the form response with a canonical URL and no-store caching. Confirming a browser prompt to resubmit that response creates another case.

The direct `SUPPORT_AI` Workers AI binding calls Cloudflare-hosted Clef with the description alone. The server validates the three decisions against allowed categories, urgencies and apps. Missing bindings, failed or timed-out calls, and incomplete or invalid decisions use deterministic text rules. D1 stores the labels and their source with the case, under the same retention and deletion rules. Staff see high urgency first, then normal and unclassified, then low. Ties use case ID order. Staff should read the report to verify the suggested classification.

## Synthetic test site and release

Keep the flag off on the checked-in configurations. Use a dedicated test database named `ts-riaklo-<key>-support` and the isolated workers.dev test site. Apply [the schema](../../workers/web/support/schema.sql) to that database. The automated Worker test uses synthetic requests, an isolated database, a local email sink and a test Access signing key. The Miniflare pin matches the version packaged with Wrangler.

Before any live enablement, link [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) for the member-data flow in the release PR and use the shared release gate. Bind the dedicated database as `SUPPORT_DB`. Bind `SUPPORT_EMAIL_ROUTE` to the existing email route with the configured `SUPPORT_EMAIL_FROM` and the existing `SUPPORT_EMAIL` restricted as its allowed sender and recipient. Scope the Access application to the staff endpoint with an assigned-staff allow policy. Configure its exact team issuer and audience in `SUPPORT_ACCESS_ISSUER` and `SUPPORT_ACCESS_AUD`. Configure `SUPPORT_RATE_LIMIT` with its own namespace and a per-minute quota. Set the maintenance trigger in the deployment environment. Verify mail delivery, staff access, and retention with synthetic data before opening intake.

Triage is dormant unless explicitly enabled. After the release PR links [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) for the Workers AI data flow and the first-response commitment, apply [the additive triage migration](../../workers/web/support/triage.sql) once to the support D1 database. Apply it after the base schema on fresh test databases. Bind Workers AI directly as `SUPPORT_AI` and verify on a test site that the acknowledgement works and the staff queue shows `triage_source: "model"` for a synthetic report. Enable the triage flag through the release gate. Set the flag to false to revert to the original receipt and queue order. Leave the nullable columns in place to preserve saved cases.

On the test site, request a legacy report URL using a synthetic ID and query value. Confirm the redirect serves an empty body and a query-free location. In Workers Traces, inspect the ingress span and the canonical page span. Confirm URL attributes omit the query and span attributes omit the synthetic request ID, title and content. Keep query-string redaction enabled and invocation logging disabled on the Workers. Use the separate request-ID log for incident lookup.
