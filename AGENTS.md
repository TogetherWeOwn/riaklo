# Engineering Guidelines

## Production facts

> Ground truth for measuring, optimizing or changing infra in this repo. Read this before any climb, cost/perf work or deploy change. Each fact cites the file and line on `main` it comes from; `t3-prodfacts` (server, hourly + before every climb/codepass) fails when a cited snippet no longer matches. If you change a cited config, update the fact in the same PR.

- **Hosting/runtime:** a Rust Cloudflare API Worker (workers-rs, wasm32) built with worker-build and a SvelteKit Cloudflare web Worker. [`wrangler.toml:2`] `main = "workers/web/index.js"` [`workers/api/wrangler.toml:2`] `main = "build/worker/shim.mjs"` [`workers/api/wrangler.toml:16`] `command = "worker-build --release"`
- **Production API data bindings:** pure Workers with no containers or SQL database. [`workers/api/wrangler.toml`] !`containers` [`workers/api/wrangler.toml`] !`d1_databases`
- **Branding:** the product name lives only in the APP_NAME var. [`workers/api/wrangler.toml:12`] `APP_NAME = "Riaklo"`
- **API environment:** one workers.dev deployment configuration with preview URLs off and no custom domain. [`workers/api/wrangler.toml:4`] `workers_dev = true` [`workers/api/wrangler.toml:5`] `preview_urls = false`
- **Observability:** Workers Logs on at full sampling. [`workers/api/wrangler.toml:8`] `enabled = true`
- **Web environments:** staging uses workers.dev and production uses a custom domain through the release gate. [`wrangler.toml:20`] `[env.staging]` [`wrangler.toml:25`] `[env.production]`
- **Web test sites:** stateless per-PR or per-row Workers live on workers.dev, with an hourly sweeper. [`wrangler.toml:30`] `[env.test]` [`.github/workflows/test-site-sweep.yml:9`] `- cron: "17 * * * *"`
- **Account test sites:** the isolated workers.dev configuration binds the site’s D1 database. [`workers/api/wrangler.auth-staging.toml:4`] `workers_dev = true` [`workers/api/wrangler.auth-staging.toml:42`] `binding = "ACCOUNTS_DB"`
- **Deploy path:** CI checks Rust and web on PRs and main pushes, then deploys and smoke-tests the web build on main. The production web job is manually dispatched through the release gate. [`.github/workflows/ci.yml:6`] `branches: [main]`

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

- Use `suite_core::billing` through the versioned core dependency. Supply a stable, opaque `AccountId`. Mapping CORE-AUTH account IDs is slice 2.
- Load the USD catalog from JSON with `Catalog::from_json`. The synthetic fixture at `crates/core/tests/fixtures/billing-test-mode.json` contains the proposed offers. Resolve active offers with `Catalog::resolve` and use the resulting single account-wide allowance. Bundle access follows configured launch availability. Standalone allowances add for apps outside the bundle. An active Drive evaluation applies if no paid offer grants Drive.
- Use `Catalog::storage_terms` with the member's opted-in extra-storage cap in decimal GB. Pass `None` for the included allowance alone. Use `StorageTerms::storage_limit_bytes` when admitting writes. Pin the catalog and resolved terms for the billing period. PAYG uses the period's average retained bytes across all enabled apps. The allowance is subtracted once and the opted-in cap bounds the billable overage. Round the resulting USD charge to cents once, half up.
- Supply one half-open UTC window per account and billing month, the opening retained bytes, and authoritative snapshots of total retained bytes after each storage change. Keep snapshot IDs stable across retries and use the authoritative sequence for changes in the same second. Quotes carry the latest balance to period end and use byte-seconds as exact usage numerators. Divide by `BillingPeriod::gb_month_byte_seconds` for decimal GB-months. At close, settle after all snapshots are reconciled. This slice uses an in-memory meter and fake `StorageChargeSink` for synthetic accounts. Live wiring requires durable snapshot and charge idempotency and the Privacy & Legal Officer's check.

## Engineering discipline
- Follow `/home/ubuntu/t3-handoff/T3-WORKING-MODEL.md` for task execution, reviews and the release gate.
- Run `cargo fmt --check`, `cargo clippy -- -D warnings`, `cargo test` and the wasm32 build locally before pushing. Keep CI lean with concurrency cancellation.
