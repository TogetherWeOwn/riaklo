# Engineering Guidelines

## Production facts

> Ground truth for measuring, optimizing or changing infra in this repo. Read this before any climb, cost/perf work or deploy change. Each fact cites the file and line on `main` it comes from; `t3-prodfacts` (server, hourly + before every climb/codepass) fails when a cited snippet no longer matches. If you change a cited config, update the fact in the same PR.

- **Hosting/runtime** uses a Rust Cloudflare API Worker (workers-rs, wasm32) built with worker-build and a SvelteKit Cloudflare web Worker. [`wrangler.toml:2`] `main = "workers/web/index.js"` [`workers/api/wrangler.toml:2`] `main = "build/index.js"` [`workers/api/wrangler.toml:26`] `command = "worker-build --release"`
- **Runtime and account storage** use Workers and D1. The test Worker has its own D1 database. [`workers/api/wrangler.toml`] !`containers` [`workers/api/wrangler.toml:39`] `[[env.production.d1_databases]]` [`workers/api/wrangler.toml:60`] `[[env.test.d1_databases]]`
- **Branding** comes from the APP_NAME var. [`workers/api/wrangler.toml:22`] `APP_NAME = "Riaklo"`
- **API environments** give the default config its own local Worker name with workers.dev off. Production keeps its Custom Domain declaration inactive with workers.dev, preview URLs, and sign-in off. It binds the core web shell to render the account sessions page on the issuer origin. The test site runs on workers.dev. [`workers/api/wrangler.toml:1`] `name = "riaklo-core-api-local"` [`workers/api/wrangler.toml:4`] `workers_dev = false` [`workers/api/wrangler.toml:28`] `[env.production]` [`workers/api/wrangler.toml:30`] `workers_dev = false` [`workers/api/wrangler.toml:31`] `preview_urls = false` [`workers/api/wrangler.toml:32`] `routes = []` [`workers/api/wrangler.toml:34`] `# routes = [{ pattern = "account.riaklo.com", custom_domain = true }]` [`workers/api/wrangler.toml:37`] `AUTH_ENABLED = "false"` [`workers/api/wrangler.toml:49`] `entrypoint = "SessionPage"` [`workers/api/wrangler.toml:51`] `[env.test]` [`workers/api/wrangler.toml:53`] `workers_dev = true`
- **API observability** uses Workers Logs and Traces at full sampling. The API logs request IDs through a loopback RPC to keep inbound request URLs out of log metadata. Query string redaction is enabled and invocation logs are off. [`workers/api/wrangler.toml:7`] `compatibility_flags = ["enable_ctx_exports"]` [`workers/api/wrangler.toml:11`] `head_sampling_rate = 1` [`workers/api/wrangler.toml:12`] `redact_query_string = true` [`workers/api/wrangler.toml:16`] `invocation_logs = false` [`workers/api/wrangler.toml:18`] `[observability.traces]` [`workers/api/wrangler.toml:19`] `enabled = true`
- **Web environments:** staging uses workers.dev and production uses a custom domain through the release gate. [`wrangler.toml:20`] `[env.staging]` [`wrangler.toml:25`] `[env.production]`
- **Web test sites:** stateless per-PR or per-row Workers live on workers.dev, with an hourly sweeper. [`wrangler.toml:30`] `[env.test]` [`.github/workflows/test-site-sweep.yml:9`] `- cron: "17 * * * *"`
- **Account test sites** use an isolated workers.dev Worker and its own D1 database. [`workers/api/wrangler.auth-staging.toml:4`] `workers_dev = true` [`workers/api/wrangler.auth-staging.toml:44`] `binding = "ACCOUNTS_DB"`
- **Billing test site** uses an isolated workers.dev Worker with its own D1 database and enables Stripe test checkout. [`workers/api/wrangler.billing-staging.toml:4`] `workers_dev = true` [`workers/api/wrangler.billing-staging.toml:41`] `binding = "ACCOUNTS_DB"`
- **Deploy path** runs Rust and web checks on PRs and main pushes, then deploys and smoke-tests the web build on main. Both production jobs are manually dispatched through the release gate. The core API release checks the main artifact against the test-site artifact, stamps the commit SHA, and applies D1 migrations before deploying. [`.github/workflows/ci.yml:6`] `branches: [main]` [`.github/workflows/core-api-release.yml`] `Match the production bundle to the staged bundle` [`.github/scripts/deploy_core_api.py`] `"migrations", "apply"`

For the API release, dispatch the test target against green main CI. The production target takes that test run and the §2 step 8 release record. The GitHub environment supplies the Cloudflare account and a credential with Worker and D1 permissions in `CORE_API_CLOUDFLARE_API_TOKEN` or `CLOUDFLARE_API_TOKEN`. Production supplies its existing database ID in `CORE_API_D1_ID`. Record the pre-migration backup and rollback evidence from §2 step 8 in the release thread. Before live sign-in, get the Privacy & Legal Officer's check on Workers Traces, which can retain request paths and other provider attributes.

If an interrupted API test run leaves resources behind, wait for that run to end. Use the staging credential to run `python3 .github/scripts/test_site_sweep.py --project riaklo --workers-and-d1 --only <site-key> --apply --delete-site`. Use the API test Worker name without its `-api` suffix as the site key. Then rerun the test release.

## What this project is
The Riaklo shared core: Kofra S3 client, accounts and auth, billing (bundles, à la carte plans, pay-as-you-go storage) and the account API every Riaklo app uses. Owner approved the Riaklo suite 2026-11-29: Rust + SvelteKit on a shared core, per-app repos, bundles plus à la carte plans and pay-as-you-go storage, all on Kofra S3. Operator: TWO Gaming LLC. Rows: `/home/ubuntu/t3-handoff/progress/riaklo.queue.md`.

## Rules
- **Rename-proof:** never hardcode the product name in crate names, identifiers, code, payloads or tests; read it from `APP_NAME`. Deployment identifiers stay in wrangler config only.
- **Public pages stay public:** never put Cloudflare Access (or any login wall) in front of public pages; only admin surfaces may use it.
- **Observability on every page:** Cloudflare RUM (Web Analytics) on every HTML page; Workers Logs + Traces on every production Worker; every error a user can see shows a request id.
- **Decision models first:** any AI step in a workflow calls a decision model (Clef, Clairic, Jev / Cloudflare Workers AI) before a heavier LLM.
- **Member data:** anything that stores or processes member data (accounts, files, billing, mail) gets the Privacy & Legal Officer's check before it goes live; the lead asks, through the queue row.
- **Storage:** member files live on Kofra S3 through the shared core's S3 client; no other object store for member data.
- **Never commit secrets** (API keys, tokens, Stripe keys). They live in Worker secrets only.
- **No README.md.**
- **Shared core contract:** apps (riaklo-drive and later ones) use this repo as a versioned Rust dependency (git tag), a pinned Git dependency for the web shell, or over its HTTP API; never copy core code into an app repo.

## Billing contract for apps

- Use `suite_core::billing` through the versioned core dependency. Derive the opaque `AccountId` with `AccountId::from_oidc` from the verified CORE-AUTH issuer and subject, or use the account ID returned by the billing entitlements API.
- Load the USD catalog from JSON with `Catalog::from_json`. The synthetic fixture at `crates/core/tests/fixtures/billing-test-mode.json` contains the proposed offers. Resolve active offers with `Catalog::resolve` and use the resulting single account-wide allowance. Bundle access follows configured launch availability. Standalone allowances add for apps outside the bundle. An active Drive evaluation applies if no paid offer grants Drive.
- Use `Catalog::storage_terms` with the member's opted-in extra-storage cap in decimal GB. Pass `None` for the included allowance alone. Use `StorageTerms::storage_limit_bytes` when admitting writes. Pin the catalog and resolved terms for the billing period. PAYG uses the period's average retained bytes across all enabled apps. The allowance is subtracted once and the opted-in cap bounds the billable overage. Round the resulting USD charge to cents once, half up.
- Supply one half-open UTC window per account and billing month, the opening retained bytes, and authoritative snapshots of total retained bytes after each storage change. Keep snapshot IDs stable across retries and use the authoritative sequence for changes in the same second. Quotes carry the latest balance to period end and use byte-seconds as exact usage numerators. Divide by `BillingPeriod::gb_month_byte_seconds` for decimal GB-months. At close, settle after all snapshots are reconciled. This slice uses an in-memory meter and fake `StorageChargeSink` for synthetic accounts. Live wiring requires durable snapshot and charge idempotency and the Privacy & Legal Officer's check.

## Engineering discipline
- Follow `/home/ubuntu/t3-handoff/T3-WORKING-MODEL.md` for task execution, reviews and the release gate.
- Run `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test` and the wasm32 build locally before pushing. Keep CI lean with concurrency cancellation.
