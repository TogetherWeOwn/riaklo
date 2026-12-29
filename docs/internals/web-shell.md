# Shared web shell

Install the core repository as the `suite-web-shell` Git dependency in a Svelte 5 app. Pin a release tag or commit SHA in the dependency URL, for example `git+ssh://git@github.com/TogetherWeOwn/riaklo.git#<release-tag>`. Commit the app's lockfile.

Import `Shell` from `suite-web-shell/Shell.svelte` and wrap the root layout's children with it. Pass `appName` from the app's server-side `APP_NAME` binding. The layout accepts an optional `home` URL and optional `navigation` and `footer` snippets. It includes the stylesheet and exposes the `--suite-*` CSS custom properties. Apps can also import `suite-web-shell/tokens.css` directly.

`secureResponse` sets the `script-src` of every page and drops the sources an app adds. The one exception is `'wasm-unsafe-eval'`. An app that runs WebAssembly adds it to `script-src` in its own SvelteKit policy. It lets the page compile WebAssembly and still blocks `eval`.

## Workers

- Run `npm ci`, `npm run check`, and `npm run build` from the core root. Use `npm run worker:dev -- --var APP_NAME:<name>` to serve the compiled Worker locally.
- A pull request labeled `preview` deploys its web shell to `ts-riaklo-pr<N>` on workers.dev and smoke-tests it (`.github/workflows/preview.yml`); removing the label or closing the PR deletes it (`preview-cleanup.yml`). The check verifies the revision, the return status, the configured Web Analytics beacon, and a matching visible and response-header request ID on error pages.
- The deployment reads the shared `APP_NAME` from the API Worker configuration. GitHub's `staging` (workers.dev test sites and previews) and `production` environments allow only `main`; previews deploy CI's bundle from main's workflow, so PR code never runs with these credentials. Each uses the `CLOUDFLARE_API_TOKEN` environment secret and the `CLOUDFLARE_ACCOUNT_ID`, `CF_WEB_ANALYTICS_TOKEN`, and `WEB_URL` environment variables. Production uses a dedicated manual Web Analytics site for its hostname.
- While the `Deploy production` workflow (`.github/workflows/deploy-production.yml`) is enabled, every merge to `main` starts a production release: the core API, then the web shell on the configured custom domain. There is no approval step. While it is disabled, a merge releases nothing. [Production](../operations/03_release.md#production) in the release runbook says when it may be enabled again. Watch errors and health after a release. To undo one, follow [Recovering](../operations/03_release.md#recovering). Merging a revert or running the workflow again from `main` is not a rollback. Either one can only start a new release of what `main` holds.

## Legal documents

The shared web Worker serves public `/legal/privacy` and `/legal/terms` on either host. For the account origin, route these paths to the same web Worker alongside CORE-AUTH's account endpoints. Keep both paths outside Cloudflare Access. The Worker adds its configured RUM beacon and request IDs on both hosts.

The Markdown under `src/lib/server/legal/` is the officer's draft body. Set the approved public values in `config.json` after owner approval. Its keys match `preview.json`, which provides synthetic values on loopback and on workers.dev when the deployment sets `LEGAL_PREVIEW=true`. Before publishing, the production deploy script runs `npm run check:legal-production`, which requires the deployment's `APP_NAME` and validates the rendered documents, and it sets `LEGAL_PREVIEW=false`.

Set the issuer's `AUTH_TERMS_URL` to the matching web build's HTTPS `/legal/terms` page and use the same `APP_NAME` on both builds. Release matching web and issuer builds together when the Terms change. Verify that the version link on the issuer's confirmation page opens the published Terms before enabling or resuming email sign-in. Keep each released Terms revision available for later reference.

Before publishing, reconcile the session, export and account closure promises with the shipped features. Verify Kofra Mail's published privacy policy and matching shared-account terms before enabling its shared sign-in. Enable paid plans only after the owner approves the billing copy and live prices.

The `/signup` preview uses synthetic configuration. The issuer records the Terms version and UTC acceptance time after explicit assent and email verification in the same transaction that creates the account. It preserves the first acceptance time for each version. Before it goes live, the release PR must link [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) that covers the member-data path and Terms evidence retention.

## Pricing

`/pricing` requires `PRICING_PAGE_ENABLED=true` and shows the free beta by default. The server loads paid offers and storage rates from `BILLING_CATALOG` only with `PAID_BILLING_ENABLED=true`. The paid preview labels its amounts as placeholders. The free page shows when sign-up opens until `ACCOUNT_SIGNUP_URL` is set. Add that URL to the production web profile after verifying that the account issuer accepts public sign-ups.

On a test-site lane, use `test_free_pricing` to verify that the free page omits paid offers even with the synthetic catalog configured. Use `test_pricing` to verify the paid preview with the same fixture.

The production deploy checks the production Wrangler profiles of the core API and the web shell. `PRICING_PAGE_ENABLED` needs no approval. To enable `PAID_BILLING_ENABLED` or another `*_ENABLED` flag, link [release evidence](../privacy/suite-golive-pack.md#evidence-needed-before-live-enablement) for each affected flow in the release PR, which serves as the release record. Then set the GitHub production variable `RELEASE_RECORD` to the release PR link, and set `<FLAG>_RELEASE_APPROVAL` to the full release commit SHA, one space and the same link. A different commit, link or flag requires its own approval value. Docs and Sheets currently require revision compaction to stay off in their own release profiles. Live billing requires its own release evidence before member use.

## Isolated test sites

Run the **Test site** workflow (`.github/workflows/test-site.yml`) from `main` with `lane` set to `pr<N>` or a lowercase, hyphen-free row slug. Supply a successful `test_run` ID that published the Worker artifact. The deployment uses its prebuilt Worker and assets on `ts-riaklo-<lane>-web.<account>.workers.dev`. Credentials and deployment config come from main.

Register one manual Web Analytics site for `<account>.workers.dev`. Cloudflare matches hostnames by suffix, so the tag serves previews and isolated lanes across the suite. Set its public beacon token as the core GitHub `staging` environment variable `CF_WEB_ANALYTICS_TOKEN` and the Docs, Drive, and Sheets `staging` environment secret of the same name. Use the same token for direct account test deployments that take `CF_RUM_TOKEN`.

The job records the smoke result and deletes its Worker. The hourly `test-site-sweep` workflow also removes leftover lane Workers and legacy per-lane Web Analytics registrations. Configure its dedicated `CLOUDFLARE_RUM_SWEEP_TOKEN` staging secret with **Account Settings Read** to list sites and **Account Settings Write** to delete expired registrations, scoped to the staging Cloudflare account. The sweep matches manually registered lane hosts on the verified workers.dev suffix.
