# Shared web shell

Install the core repository as the `suite-web-shell` Git dependency in a Svelte 5 app. Pin a release tag or commit SHA in the dependency URL, for example `git+ssh://git@github.com/TogetherWeOwn/riaklo.git#<release-tag>`. Commit the app's lockfile.

Import `Shell` from `suite-web-shell/Shell.svelte` and wrap the root layout's children with it. Pass `appName` from the app's server-side `APP_NAME` binding. The layout accepts an optional `home` URL and optional `navigation` and `footer` snippets. It includes the stylesheet and exposes the `--suite-*` CSS custom properties. Apps can also import `suite-web-shell/tokens.css` directly.

## Workers

- Run `npm ci`, `npm run check`, and `npm run build` from the core root. Use `npm run worker:dev -- --var APP_NAME:<name>` to serve the compiled Worker locally.
- Main CI deploys and smoke-tests the exact main web build on workers.dev. The check verifies the revision, the return status, the configured Web Analytics beacon, and a matching visible and response-header request ID on error pages.
- The deployment reads the shared `APP_NAME` from the API Worker configuration. GitHub's `staging` and `production` environments allow only `main`. Each uses the `CLOUDFLARE_API_TOKEN` environment secret and the `CLOUDFLARE_ACCOUNT_ID`, `CF_WEB_ANALYTICS_TOKEN`, and `WEB_URL` environment variables. Production uses a dedicated manual Web Analytics site for its hostname.
- For production, record the §2 step 8 evidence and release reviewer approval in the releasing T3 thread before dispatching CI on `main`. Supply that thread link and the successful main staging run ID. The workflow verifies the run and SHA, downloads the staged web build, and deploys to the configured custom domain. Record the previous Worker version for rollback before deploying, then watch errors and health for at least 30 minutes as required by the release gate.

## Legal documents

The shared web Worker serves public `/legal/privacy` and `/legal/terms` on either host. For the account origin, route these paths to the same web Worker alongside CORE-AUTH's account endpoints. Keep both paths outside Cloudflare Access. The Worker adds its configured RUM beacon and request IDs on both hosts.

The Markdown under `src/lib/server/legal/` is the officer's draft body. Set the approved public values in `config.json` after owner approval. Its keys match `preview.json`, which provides synthetic values on loopback and on workers.dev when the deployment sets `LEGAL_PREVIEW=true`. `npm run build:production` requires the deployment's `APP_NAME` and validates the rendered documents before building. The production deploy script runs the same check before publishing the staged artifact and sets `LEGAL_PREVIEW=false`.

Set the issuer's `AUTH_TERMS_URL` to the matching web build's HTTPS `/legal/terms` page before enabling email sign-in. Use the same `APP_NAME` on both builds. Verify that the exact version link on the issuer's confirmation page opens the published Terms. The issuer records the accepted version and UTC time after explicit assent and email verification. It preserves the first acceptance time for each version.

Before publishing, reconcile the session, export and account closure promises with the shipped features. Verify Kofra Mail's published privacy policy and matching shared-account terms before enabling its shared sign-in. Enable paid plans only after the owner approves the billing copy and live prices.

The `/signup` preview exercises the Terms form and server-issued acceptance record using synthetic configuration. CORE-AUTH #3 creates accounts after verified magic-link redemption in `redeem_magic_link`, through `Store::upsert_account`. In the member sign-up flow, include the legal links, tie the checked version to the verified sign-up flow, then persist `termsVersion` and UTC `acceptedAt` for the opaque `accounts.sub` with account creation. Preserve the initial record on retries and routine sign-ins. Keep the matching Terms revision available for later reference. The Privacy & Legal Officer must check the member-data path before it goes live.

## Pricing

`/pricing` is disabled unless `PRICING_PAGE_ENABLED=true`. The preview renders on the server from the same `BILLING_CATALOG` JSON used by the billing API. Set the CI dispatch input `test_pricing` on a test-site lane to verify it with `crates/core/tests/fixtures/billing-test-mode.json`. The page labels all amounts as placeholders and points the sign-up link at the configured account issuer. The issuer must launch before the link can accept public sign-ups. The page has no checkout and uses the shell's RUM beacon and request IDs.

## Isolated test sites

Run CI from `main` with `lane` set to `pr<N>` or a lowercase, hyphen-free row slug. Supply a successful `test_run` ID that published the Worker artifact. The deployment uses its prebuilt Worker and assets on `ts-riaklo-<lane>-web.<account>.workers.dev`. Credentials and deployment config come from main.

Register one manual Web Analytics site for `<account>.workers.dev`. Cloudflare matches hostnames by suffix, so the tag serves main staging and isolated lanes across the suite. Set its public beacon token as the core GitHub `staging` environment variable `CF_WEB_ANALYTICS_TOKEN` and the Docs, Drive, and Sheets `staging` environment secret of the same name. Use the same token for direct account test deployments that take `CF_RUM_TOKEN`.

The job records the smoke result and deletes its Worker. The hourly `test-site-sweep` workflow also removes leftover lane Workers and legacy per-lane Web Analytics registrations. Configure its dedicated `CLOUDFLARE_RUM_SWEEP_TOKEN` staging secret with **Account Settings Read** to list sites and **Account Settings Write** to delete expired registrations, scoped to the staging Cloudflare account. The sweep matches manually registered lane hosts on the verified workers.dev suffix.
