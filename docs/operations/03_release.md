# Release runbook

How Riaklo ships. Every merge to `main` deploys production; release tags only record what is live.

## Production

`.github/workflows/deploy-production.yml` runs on every push to `main`: it reads the release journal, inspects production, builds, opens a journal entry, publishes, verifies both hostnames, closes the entry and posts a `deploy / production` commit status. There is no approval, staging step, or schedule in front of it. A newer merge waits behind a running deploy and replaces any older waiting one, so the latest `main` is always the one that deploys.

- **Inspection.** `deploy_core_api.py --preflight` lists blank or malformed secrets and variables together, then checks the launch flags, reads both Workers, both hostnames and the database, and sends only reads. To run it without deploying, dispatch `core-prod-inspect.yml` on `main`. It does not read the journal. It cannot prove that a token may write, that DNS resolves or that a certificate is issued.
- **What may be released.** A first release needs neither Worker nor hostname to exist, and no earlier successful release in the journal. An upgrade needs both Workers and both hostnames. Anything else stops before a write unless an unfinished release explains it. A Worker counts as absent only when its deployment reads as missing and no Custom Domain, and no route in either hostname's zone, points at it. Every read until the release deploys it must agree, and nothing may route to the web Worker until the API passes. Anything else stops the release, retries included, before the next upload or migration. The web checks, support DNS included, finish before that read, and the release then hands their prepared upload straight to Wrangler. No read covers the time inside Wrangler until Cloudflare takes the upload. A change made then is replaced, and the next read stops the release before the API with the database and the open entry unchanged. Only a conditional write from Cloudflare or no other writer during a release closes that gap. A blank version ID also stops the release, and so does a deployment list whose dates contradict Cloudflare's order, which puts the deployment that takes traffic first. So does a list on a later page, with more than one page or with a count its rows do not match, because the release does not fetch later pages.
- **Hostnames.** `WEB_URL` must differ from the API hostname. The release stops if another Worker owns either name or has a route that covers any of its traffic, over either scheme and on any path, if an unattached name already has an `A`, `AAAA` or `CNAME` record, or if the zone cannot be read. It checks both names when planning, again just before each upload, migration and hostname request, and last after both final smoke checks.
- **Taking a hostname.** Wrangler is never given one, because in CI it replaces whatever holds it. The release attaches a free name itself with every override off, so Cloudflare is left to refuse a taken one, and it sends no hostname request for a name it saw attached. Never run `wrangler deploy` for production by hand. The API config declares its route, so that command can take the hostname from its owner.
- **Database.** The release identifies it by ID. The `ACCOUNTS_DB` binding of the deployed API, `CORE_API_D1_ID` and the database of an unfinished release must agree, the name must match the config and the database must use Time Travel storage. Only a first release creates one, and only when none has that name. A database is never adopted by name. If one exists and nothing identifies it, check it and set `CORE_API_D1_ID`.
- **Order.** A web Worker that does not exist yet is deployed first without a hostname, because the API binds it. Then the database, migrations, the API, its hostname on a first release, the API smoke check, the web Worker, its hostname on a first release, the web smoke check, the API smoke check again and a last read of both Workers, both names and the database binding. An existing web Worker is not updated until the API passes, so a new API must work with the previous release's `SessionPage`.
- **Journal.** Commit statuses named `release / production YYYY-MM` on the repository's first commit. A `pending` entry records the database ID, both Worker versions and both hostnames from before the first write, and `success` closes it only when the last read shows the versions Wrangler reported for this release's uploads, the release's database and both hostnames attached. A rollback, another change or a failed read leaves the entry open and the release failed. An unfinished entry stops every later release until the `production` variable `CORE_API_RELEASE_RESUME` holds its run ID. Retries keep the first entry and must use its hostnames.
- **Migrations** run in the deploy, so a migration must leave the release that is still running working. Add first, remove later: a PR that drops or renames a table or column, or adds a `NOT NULL` column without a `DEFAULT`, fails the `Migrations` check. Remove something only in a release after the one that stopped using it, and say so with `-- contract: <that release>` in the migration.
- **Launch flags.** `deploy_core_api.py` refuses a production config with sign-in, sign-up, Mail sign-in or member closure on, and `release_preflight.py` fails the deploy when another gated flag is on without its approval for the exact commit. While a flag is on, each later merge's deploy fails before anything ships until its approval names that commit, so settle that before turning a flag on.
- **After a deploy**, watch errors and health. Fix forward, or merge a revert. `workflow_dispatch` on `main` redeploys the current commit, for example after changing a variable or secret.
- **Environments.** `production` admits only `main` and has no reviewers or wait timer. `staging` holds the workers.dev test-site credentials and admits only `main`; previews deploy from main's workflow, and a PR's code only runs in CI, which has no secrets.

## Previews

Label a same-repository PR `preview` to deploy its web shell to `ts-riaklo-pr<N>` on workers.dev (`preview.yml`). The deploy ships the bundle CI built for the PR's current commit, so it appears once CI passes; every push redeploys it and the workflow comments the URL. Removing the label or closing the PR deletes it (`preview-cleanup.yml`), and a daily run retries failed deletions. The hourly `test-site-sweep` also deletes a preview after 24 hours without a push; the next push brings it back. Use synthetic data only.

## Release tags

`release.yml` tags a commit that is already live, so a tag or GitHub release never gates a deploy.

| Channel | Trigger | What it produces |
| --- | --- | --- |
| nightly | Scheduled (`17 9 * * *`) or manual `nightly` | A prerelease tagged `suite-core-vX.Y.Z-nightly.YYYYMMDD.N` for `main`, only when its production deploy succeeded and it is at least 20 hours and one commit past the last nightly |
| stable | Push a `suite-core-vX.Y.Z` tag, or manual `stable` | A release for the latest nightly's commit, or for the tagged commit if it is live |
| preview | Manual only | An untagged draft release for any branch, never published |

Set the repository variable `PAUSE_NIGHTLY=true` to stop scheduled nightlies. Manual runs still work.

The version comes from the tag and is stamped into the build in memory. After a stable release, the `finalize` job commits `chore(release): prepare vX.Y.Z` to `main` as the Release App, retrying a rebase up to five times, because `main` moves while the job runs. That commit deploys like any other.

## One-time setup

1. Create a GitHub App with contents write on this repository. Store `RELEASE_APP_ID` and `RELEASE_APP_PRIVATE_KEY` as secrets.
2. In the `production` environment set the secrets `CLOUDFLARE_API_TOKEN` and `CORE_API_CLOUDFLARE_API_TOKEN` and the variables `CLOUDFLARE_ACCOUNT_ID`, `CF_WEB_ANALYTICS_TOKEN` (the production Web Analytics beacon) and `WEB_URL` (the public https origin). A secret set to an empty value reads as blank in Actions, so run the preflight after setting it. `CORE_API_D1_ID` is optional: a first release creates the database, and the deployed API binding identifies it afterwards. Setting it makes any mismatch stop the release. Besides Worker and D1 write access, the inspection needs Zone Read, DNS Read and Workers Routes Read on the zone, for both tokens.
3. Optional: add `DISCORD_RELEASE_WEBHOOK_URL` for announcements.

## Recovering

- A release that did not finish keeps its journal entry. The run log and the refusal on the next run name the database ID, both Worker versions from before and the time the release opened. That time is the D1 recovery point, inside the [Time Travel window](d1-restore.md). Choose one of the following.
  - **Fix forward.** Set `CORE_API_RELEASE_RESUME` to the run ID, then re-run the job or merge the fix. Keep `WEB_URL` as it was. A retry for other hostnames is refused before it writes. If a name was taken during the release, settle it with whoever holds it first. After an unfinished first release, a fix that changes `SessionPage` needs the web Worker deleted before the retry, which is safe while it has no hostname.
  - **Roll back an upgrade.** Run `wrangler rollback <version> --name riaklo-core-api`, then the same for `riaklo-core-web`. Keep the database. Migrations only add to the schema, so the previous release runs on it, and later writes and erasures stay. A rollback does not move a hostname.
  - **Undo a first release.** There is no earlier version. Remove the Custom Domains, delete the API Worker, then the web Worker. Keep the database. The next release reuses it, and `CORE_API_RELEASE_RESUME` is still required.
  - **Repair damaged data.** Follow [d1-restore.md](d1-restore.md) from the recovery point. Time Travel drops every later write and brings erased accounts back. Capture closure evidence before restoring, replay it, and reconcile the other writes by hand.
- A release stuck as a draft holds no tag. Delete it and start again.
- If the finalize push fails five times, make the version bump by hand with `node .github/scripts/set-release-version.cjs X.Y.Z`.
