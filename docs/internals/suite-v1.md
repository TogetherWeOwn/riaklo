# Signed-in suite v1

The account issuer hosts `/account/apps` and `/account/plan`. Both require an active issuer session and use the same member entitlement projection as the bearer API. The account home links to these pages when the suite is enabled. The web Worker renders through the private `ACCOUNT_SHELL` binding used by the sessions page. Responses are private and non-cacheable. The issuer supplies the RUM token and the request ID.

## App integration

Pin a core Git release or commit using the [shared web shell installation](web-shell.md). Import `Shell` and the `SuiteV1` type from `suite-web-shell/Shell.svelte`. Fetch `GET /billing/v1/suite` on your server with the signed-in member's CORE-AUTH access token in the `Authorization: Bearer` header. Pass the successful response's launcher to `Shell` as `launcherV1={suite.launcher}` and link to `/account/plan` on the configured issuer. Keep the token on the server.

- `entitlements` is the same payload as `GET /billing/v1/entitlements`, including the account-wide allowance and current plan keys.
- `launcher` contains Drive, Docs or Sheets when the app is launched in `BILLING_CATALOG.launched_apps`, the member has its entitlement, and its destination is configured.
- `exports` contains configured export destinations for the member's `export_apps`. An app can appear here after its paid entitlement or launch availability ends. Enforce export authorization and file ownership in the destination app.
- `storage` uses the existing `GET /billing/v1/storage` projection and adds `retained_bytes` from the highest-sequence snapshot received in the UTC billing month. Usage snapshots report absolute totals. Projected charges require a contiguous history from the opening balance. Unknown usage and unavailable projections are `null`. A suspended opt-in needs new terms before it can apply again. Estimated charges are USD cents.
- With the suite off the endpoint returns 404. When enabled it returns 401 for a missing or invalid token. API errors carry `request_id`. The server derives the member from the token or session cookie.

## Synthetic test site

Leave `SUITE_NAV_ENABLED` unset or set it to `false` for standard deployments. To prove the feature, enable it alongside `AUTH_ENABLED`, `PAID_BILLING_ENABLED`, `BILLING_TEST_ENABLED`, and `BILLING_METERING_TEST_ENABLED` on the isolated workers.dev issuer with its own D1 database and Web Analytics registration. Use the same `BILLING_CATALOG` as the pricing page. Configure `SUITE_APP_LINKS` as a JSON object keyed by app, with HTTPS `launch` and `export` URLs. An omitted setting leaves the launcher and exports empty. An invalid setting fails closed. Export URLs should take the member directly to each owning app's export entry point.

To exercise provider controls, set `STRIPE_TEST_PORTAL_CONFIGURATION` to an isolated Stripe sandbox portal configuration. Allow subscription cancellation and price changes in that configuration. For each permitted destination price, use the matching plan key as its lookup key and the matching monthly USD amount from the catalog. Keep the Stripe key in a Worker secret. The portal uses the customer on the member's linked subscription. The existing webhook updates entitlements after Stripe applies the change, and the same export links remain available on return to Your plan.

Use two synthetic members with different plans and storage balances. Verify that a disabled app and an unentitled app both stay out of the launcher, that the API and rendered pages agree, and that one member cannot manage another's subscription. Check that the included allowance and projection update after a downgrade and that export links persist after cancellation. Verify the configured beacon and matching request IDs. Turn off the flag and check the new routes return 404, then remove the site's Workers, database, and Web Analytics registration.

The release PR must link [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) for each affected flow before this processes live member data.
