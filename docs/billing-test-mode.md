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

For an in-place test downgrade, use a single monthly USD Stripe sandbox price with quantity one. Set the price's lookup key to the destination plan key and its amount to the offer in `BILLING_CATALOG`. The original Checkout price is recognized by its Stripe price ID.

Use `workers/api/wrangler.billing-staging.toml` as a template for an isolated workers.dev Worker and its dedicated D1 database. Apply all D1 migrations. Set `AUTH_ISSUER` to that Worker's exact workers.dev origin, set `CF_RUM_TOKEN` to the site's registered analytics token, and load `BILLING_CATALOG` from `crates/core/tests/fixtures/billing-test-mode.json`. Set `APP_NAME` from the API configuration and `GIT_SHA` to the deployed commit. Configure the OIDC signing key and Stripe test API key as Worker secrets. Register `/billing/webhook` in the same Stripe sandbox for `checkout.session.completed` and `customer.subscription.created`, `.updated`, `.deleted`, `.paused`, and `.resumed`, using API version `2025-02-24.acacia`. Bind its signing secret to `STRIPE_WEBHOOK_SECRET`. Billing defaults off and requires `BILLING_TEST_ENABLED=true` on the isolated Worker.

The billing site uses seeded sign-in sessions and has no email delivery or scheduled pruning. In its dedicated D1 database, insert an `accounts` row with a new random subject, an `example.test` email address, and the current Unix time. Generate an independent 32-byte random value and encode it as unpadded base64url for the `__Host-session` cookie. Insert an `auth_sessions` row with the base64url SHA-256 digest of that cookie value, the subject, the current Unix time, and an expiry one hour later.

Send that cookie to `/authorize` using the configured `staging-client`, its registered callback, `response_type=code`, `scope=openid`, and an S256 PKCE challenge. Read the code from the redirect's `Location` header and exchange it at `/token` with the original verifier. Check the returned ID token's issuer and subject and use the access token for the billing requests. If the five-minute access token expires during the test, repeat the exchange with a fresh authorization code.

Confirm that the account starts with zero allowance and receives the configured allowance after a Stripe test-card payment. Deliver the event again and verify it leaves one subscription. Downgrade and cancel the synthetic subscription, then replay an older subscription event. Verify the paid access and allowance reflect the latest state and the original export rights persist. Verify signature errors carry a request ID. Remove the Stripe webhook and synthetic customer, and delete the test Worker, D1 database, and analytics site. The hourly Cloudflare sweep backs up Worker and D1 cleanup.

For PAYG estimates, apps use the same opaque billing ID and the catalog-based terms when creating a `StorageMeter`. Supply authoritative retained-byte snapshots and the account's opted-in cap. Storage quotes and the synthetic charge sink remain in the shared core. Charging storage through Stripe and enabling billing with member data require separate live wiring and Privacy & Legal review.
