# Billing test mode

`POST /billing/checkout` accepts an account API bearer token and `{"plan":"drive"}`. The other plan keys are `docs`, `sheets`, `mail`, and `bundle`. The server derives the account from the CORE-AUTH issuer and subject. The configured catalog selects available plans and sets the USD monthly price. Checkout disables Stripe Adaptive Pricing to preserve that price and currency. The response provides a Stripe-hosted checkout URL. A second request for the same pending plan reuses that session. An overlapping subscription must end before the account can buy a replacement.

`GET /billing/v1/entitlements` uses the caller's CORE-AUTH access token to look up that member. Apps can consume this versioned API directly.

| Field | Meaning |
| --- | --- |
| `account_id` | Opaque billing ID for the verified issuer and subject |
| `active_plans` | Active standalone plan keys and `bundle` when subscribed |
| `bundle_active` | Whether the member has an active bundle |
| `apps` | App access granted by those plans under the current catalog |
| `included_storage_bytes` | One account-wide allowance in decimal bytes |
| `export_apps` | Apps where the member may export their own retained data |

Use `apps` and the allowance for paid features and writes. Use `export_apps` for the member's export authorization alongside the app's ownership checks. Cancellation or a downgrade removes the affected paid access and allowance while preserving export rights. The earlier `GET /billing/entitlements` continues to return `account_id`, `apps`, and `included_storage_bytes`.

A signed `checkout.session.completed` event must match the stored test session and paid amount. Subscription lifecycle events refresh the current Stripe test subscription into D1. Stripe event IDs are recorded atomically with the updated state, and delayed deliveries refresh from Stripe's current state. After the first refresh, the entitlement API reads from D1. Existing linked checkouts are initialized on first use.

For an in-place test downgrade, use one monthly USD Stripe sandbox price with quantity one. The lookup key is `suite_catalog_v2_<plan>` or the original destination plan key, and the amount must match `BILLING_CATALOG`. The original Checkout price is recognized by its Stripe price ID.

`python3 scripts/stripe-test-catalog.py` verifies the Milestone 3 sandbox products and prices against the shared catalog. Supply `APP_NAME` and the Stripe test credential through `STRIPE_TEST_SECRET_KEY`. Pass `--apply` to create missing prices and their products. The invite evaluation's zero-dollar price is a catalog reference. Its allowance continues to come from the invite, outside Checkout. The extra storage price is a per-GB-month reference for arrears settlement. Use the core meter's rounded USD total for the test invoice item, including when usage is a fractional GB-month.

Use `workers/api/wrangler.billing-staging.toml` as a template for an isolated workers.dev Worker and its dedicated D1 database. Apply all D1 migrations. Set `AUTH_ISSUER` to that Worker's exact workers.dev origin, set `CF_RUM_TOKEN` to the suite's shared staging analytics token, and load `BILLING_CATALOG` from `crates/core/tests/fixtures/billing-test-mode.json`. Set `APP_NAME` from the API configuration and `GIT_SHA` to the deployed commit. Configure the OIDC signing key and Stripe test API key as Worker secrets. Register `/billing/webhook` in the same Stripe sandbox for `checkout.session.completed` and `customer.subscription.created`, `.updated`, `.deleted`, `.paused`, and `.resumed`, using API version `2025-02-24.acacia`. Bind its signing secret to `STRIPE_WEBHOOK_SECRET`. Billing defaults off. The isolated test Worker requires both `PAID_BILLING_ENABLED=true` and `BILLING_TEST_ENABLED=true`.

The billing site uses seeded sign-in sessions and has no email delivery or scheduled pruning. In its dedicated D1 database, insert an `accounts` row with a new random subject, an `example.test` email address, and the current Unix time. Generate an independent 32-byte random value and encode it as unpadded base64url for the `__Host-session` cookie. Insert an `auth_sessions` row with the base64url SHA-256 digest of that cookie value, the subject, the current Unix time, and an expiry one hour later.

Send that cookie to `/authorize` using the configured `staging-client`, its registered callback, `response_type=code`, `scope=openid`, and an S256 PKCE challenge. Read the code from the redirect's `Location` header and exchange it at `/token` with the original verifier. Check the returned ID token's issuer and subject and use the access token for the billing requests. If the five-minute access token expires during the test, repeat the exchange with a fresh authorization code.

Confirm that the account starts with zero allowance and receives the configured allowance after a Stripe test-card payment. Deliver the event again and verify it leaves one subscription. Downgrade and cancel the synthetic subscription, then replay an older subscription event. Verify the paid access and allowance reflect the latest state and the original export rights persist. Verify signature errors carry a request ID. Remove the Stripe webhook and synthetic customer, and delete the test Worker, D1 database, and analytics site. The hourly Cloudflare sweep backs up Worker and D1 cleanup.

For PAYG estimates, apps use the same opaque billing ID and the catalog-based terms when creating a `StorageMeter`. Supply authoritative retained-byte snapshots and the account's opted-in cap. Storage quotes and the synthetic charge sink remain in the shared core. Charging storage through Stripe and enabling billing with member data require separate live wiring and Privacy & Legal review.

## Invoice and receipt reconciliation

Use the isolated Worker and database names in `workers/api/wrangler.reconciliation-staging.toml`. Enable `BILLING_RECON_TEST_ENABLED` only on this synthetic workers.dev site, alongside `BILLING_TEST_ENABLED`. Use a Stripe sandbox key and register `invoice.finalized`, `invoice.paid`, `invoice.payment_failed` and `invoice.voided` in addition to the checkout and subscription events above. The config registers the hourly reconciliation cron, sets a synthetic USD spend threshold in cents, and binds `BILLING_RECON_ALERTS`. Deploy the named internal alert receiver first. It accepts a JSON POST and returns a 2xx status after accepting the alert.

Seed `billing_recon_periods` for the expected invoices of synthetic linked checkouts. Pin the verified entitlement plan, its Stripe price ID, and the USD plan charge in cents for that window. Use the exact service period of the recurring Stripe line. Use the account-wide quote from `StorageMeter` with that period's pinned storage terms for `metered_cents`. Use zero for a settled zero charge and NULL for an absent settlement. When an account has multiple subscriptions, assign the account's storage charge to one invoice and use zero on the others. Record nonzero storage on one USD invoice-item line on a subscription-linked invoice with `metadata[billing_component]=storage` and the metered service period. This can be the next renewal invoice when storage settles after the plan invoice. Pin a new window for a changed plan and retain the prior window's inputs. The job reports prorations and other unexplained invoice lines as mismatches.

The job revisits seeded windows closed between two hours and 30 days ago. It checks up to 20 windows and reads up to 20 invoices per linked subscription, from one day before the oldest checked service period through the run time. It alerts on either limit when there is more data to examine. After matching plan and storage lines by their service periods, it checks each matched invoice’s total and receipt. The spend total includes all scanned USD payments, including renewal and unexplained invoices. An unexplained invoice also raises a mismatch alert. The latest findings are written back to the window. An empty findings array indicates a match. Missing windows in the input manifest have no expected invoice to check, so seed the window even when a meter settlement or Stripe invoice is missing.

After a checkout is linked, the signed webhook records delivery counts and flags an event on its first arrival if a strictly newer event for the same Stripe object has already arrived. Events in the same Stripe second have no reliable time order. Reconciliation follows the current Stripe invoice and charge state, so an older delivery cannot roll that state back. The entitlement handler continues to refresh subscription changes from Stripe and preserve export rights.

Workers Logs receive a summary with a request ID, counts, and USD totals. A mismatch, incomplete scan or spend-limit breach also sends that summary to the alert receiver. The summary contains no account IDs, Stripe IDs or receipt URLs. The job uses read-only Stripe calls. Keep the feature off outside synthetic staging. Live billing requires Privacy & Legal review.

## Failed-renewal handling (dormant)

`BILLING_DUNNING_ENABLED=true` turns on dunning for a synthetic workers.dev test site (`workers/api/wrangler.dunning-staging.toml`) next to `PAID_BILLING_ENABLED` and `BILLING_TEST_ENABLED`. It is off by default and absent from production config. Register `invoice.payment_failed` and `invoice.paid` on the Stripe sandbox webhook. In the sandbox's subscription settings, retry failed payments on days 1, 3, 5 and 7 and leave the subscription past due when the retries run out. Do not cancel it: the policy ends access itself on day 21, and a Stripe cancellation would withdraw the plan early. The core policy (`DunningPolicy`) mirrors that schedule and decides access from the age of the first failure:

- **Days 0–7, retrying.** Full access. The member notice shows the next retry and the date read-only starts.
- **Days 7–21, read-only.** The plan stays entitled but `entitlements.access` is `read_only` and `storage.uploads_paused` is `true`. Apps must reject writes. `storage_limit_bytes` drops to the bytes already retained, `can_quote` is `false` and storage quotes are refused with `payment_overdue`. Open, download and export keep working.
- **After day 21, lapsed.** Paid access ends (`access` is `suspended`, no active plans or launcher links). Export rights stay, as for any ended plan.
- **Payment.** `invoice.paid` for the invoice that opened the cycle, or an active subscription snapshot, closes it and restores everything. A subscription that ended (`canceled`) closes its cycle too, so a stale cycle never restricts a later plan. A payment that arrives before any failure is stored as a closed cycle, so a failure created earlier but delivered later cannot open one.

Every phase carries a member notice (`entitlements.dunning`) with a stable `code`, the dates, `exports_kept: true` and the `request_id` of the response. The account plan page shows it as a support reference. The notice holds no Stripe or account identifiers.

Webhook deliveries are recorded by Stripe event ID in `billing_dunning_events`, so a replay changes nothing. Events older than the stored cycle are recorded and ignored, so out-of-order delivery cannot reopen a paid cycle. The cycle row is written with a version check and the receipt is written in the same batch only when that write wins, so a lost race returns a retryable error and Stripe redelivers. An ignored event is recorded only if the cycle row is still at the version the decision was made on. A first charge that fails (`billing_reason=subscription_create`) is not a renewal and is ignored.

Synthetic journey: `python3 scripts/dunning-journey.py` signs test events with the site's webhook secret and backdates their Stripe `created` time to move through the phases on one site. It checks each phase, a replayed event, a stale event, a bad signature (which must carry a request ID) and recovery, then prints request IDs only. Delete the Worker, D1 database and Stripe webhook afterwards. Live use needs the Privacy & Legal Officer's check.

## Drive paid smoke

The paired smoke uses freshly seeded synthetic accounts and a Stripe sandbox. It opens hosted Checkout through Drive and pays the exact session with the Stripe CLI test fixture flow. It checks the Core entitlement and Stripe receipt, uploads a small file through Drive, and cancels the subscription in Stripe. The same signed-in workspace must then reject writes and export the original bytes. The smoke exercises cancellation via the sandbox API. It uses Drive's isolated storage fixture and records request IDs without writing checkout URLs, receipts, or credentials to the run output. [Stripe CLI Checkout fixture](https://github.com/stripe/stripe-cli/blob/master/pkg/fixtures/triggers/checkout.session.completed.json)

Use clean candidate checkouts of both repositories. Install the locked dependencies with `npm ci` in Core, `npm ci --prefix workers/api` in Core, and `npm ci --prefix web` in Drive. Use Node 24 and install `worker-build` and the `wasm32-unknown-unknown` Rust target. The runner builds both Rust Workers and the Drive web Worker from the checked-out commits before provisioning the lane.

Supply the staging credentials `CLOUDFLARE_ACCOUNT_ID` and `CLOUDFLARE_API_TOKEN`, the shared staging `CF_WEB_ANALYTICS_TOKEN`, and a sandbox `STRIPE_TEST_SECRET_KEY` with Checkout, payment method, invoice, charge, customer, subscription and webhook endpoint access. From Drive, run this command with the absolute path to the Core checkout and a fresh lane slug.

```sh
python3 -B web/tests/paid_smoke.py /path/to/core drivepaidsmoke123
```

The run applies both sets of D1 migrations and uses a separate database for each Worker that needs one. It verifies the deployed Core and Drive web revisions, sets up a temporary Stripe webhook, and removes the customer, webhook, Workers and databases on exit. The run expires any unfinished Checkout. Stripe retains sandbox transaction history and its automatically generated Checkout catalog records. For an interrupted run, remove the lane with Drive's test-site sweep and remove the Stripe test webhook for the printed lane. Use Stripe sandbox records for that webhook and Checkout to identify and remove any remaining synthetic customer. Production stays dormant until CORE-PROD. Live member data requires the Privacy & Legal Officer's check.

## Repriced catalog smoke

Run `python3 -B scripts/smoke-billing-catalog.py pr123` from a clean Core checkout with the same staging credentials and Core build dependencies as the Drive paid smoke. Use your PR's number or a fresh `catalogv2` row slug. The runner enables Drive, Docs and Sheets on its isolated workers.dev site. It verifies the three standalone Stripe test receipts and their shared 120 GB allowance, then publishes a synthetic balance and checks the quote and explicit confirmation through Your plan. It checks the 80% and 100% notices, upload pause and retained export grants in the versioned API. It also replays the original Stripe test Checkout event and compares the entitlement receipt and storage status. It cancels the standalones before purchasing the $12 bundle and checks its 250 GB allowance and retained export access after cancellation. Overlapping allowances and the write admission boundary are exercised by the core unit tests.

The runner deletes and verifies removal of the Stripe test webhook, synthetic customers, Workers and D1 database. If the run is interrupted, sweep the named Core site with `.github/scripts/test_site_sweep.py` and clean up its Stripe test webhook and customers using the sandbox records.
