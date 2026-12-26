# Release runbook

How Riaklo ships. Every merge to `main` deploys production; release tags only record what is live.

## Production

`.github/workflows/deploy-production.yml` runs on every push to `main`: it builds the API Worker and the web shell, applies D1 migrations, deploys the core API, then the web shell, and posts a `deploy / production` commit status. There is no approval, staging step, or schedule in front of it. A newer merge waits behind a running deploy and replaces any older waiting one, so the latest `main` is always the one that deploys.

- **Migrations** run in the deploy, so a migration must leave the release that is still running working. Add first, remove later: a PR that drops or renames a table or column, or adds a `NOT NULL` column without a `DEFAULT`, fails the `Migrations` check. Remove something only in a release after the one that stopped using it, and say so with `-- contract: <that release>` in the migration.
- **Launch flags.** `deploy_core_api.py` refuses a production config with sign-in, sign-up, Mail sign-in or member closure on, and `release_preflight.py` fails the deploy when another gated flag is on without its approval for the exact commit. While a flag is on, each later merge's deploy fails before anything ships until its approval names that commit, so settle that before turning a flag on.
- **After a deploy**, watch errors and health. Fix forward, or merge a revert. `workflow_dispatch` on `main` redeploys the current commit, for example after changing a variable or secret.
- **Environments.** `production` admits only `main` and has no reviewers or wait timer. `staging` holds the workers.dev test-site credentials and admits only `main`; previews deploy from main's workflow, and a PR's code only runs in CI, which has no secrets.

## Previews

Label a same-repository PR `preview` to deploy its web shell to `ts-riaklo-pr<N>` on workers.dev (`preview.yml`). The deploy ships the bundle CI built for the PR's current commit, so it appears once CI passes; every push redeploys it and the workflow comments the URL. Removing the label or closing the PR deletes it (`preview-cleanup.yml`), and a daily run retries failed deletions. After reopening a PR, add the label again to get its preview back; if the old label is still there, remove it first. The hourly `test-site-sweep` also deletes a preview after 24 hours without a push; the next push brings it back. A branch with two open PRs gets no new preview, because GitHub lists both on each CI run. A PR never gets a bundle that CI built for another PR, even a closed one from the same branch and commit. Use synthetic data only.

## Release tags

`release.yml` tags a commit that is already live, so a tag or GitHub release never gates a deploy.

| Channel | Trigger | What it produces |
| --- | --- | --- |
| nightly | Scheduled (`17 9 * * *`) or manual `nightly` | A prerelease tagged `suite-core-vX.Y.Z-nightly.YYYYMMDD.N` for `main`, only when its production deploy succeeded and it is at least 20 hours and one commit past the last nightly |
| stable | Push a `suite-core-vX.Y.Z` tag, or manual `stable` | A release for the latest nightly's commit, or for the tagged commit if it is live |
| preview | Manual only | An untagged draft release for any branch, never published |

Set the repository variable `PAUSE_NIGHTLY=true` to stop scheduled nightlies. Manual runs still work.

The version comes from the tag and is stamped into the build in memory. After a stable release, the `finalize` job pushes the version to the branch `release/record-<tag>` and opens the pull request `chore(release): prepare <tag>`. `main` records the version once that pull request merges. That merge deploys like any other.

## One-time setup

1. Keep **Allow GitHub Actions to create and approve pull requests** on under Settings > Actions > General. `finalize` opens the version pull request with the workflow's own token, so it needs no app or key.
2. In the `production` environment set the secrets `CLOUDFLARE_API_TOKEN` and `CORE_API_CLOUDFLARE_API_TOKEN` and the variables `CLOUDFLARE_ACCOUNT_ID`, `CF_WEB_ANALYTICS_TOKEN` (the production Web Analytics beacon) and `WEB_URL` (the public https origin). `CORE_API_D1_ID` is optional: the deploy finds or creates the database by name and prints its ID.
3. Optional: add `DISCORD_RELEASE_WEBHOOK_URL` for announcements.

## Merging the version pull request

After a stable release, open the pull request that `finalize` prints.

1. Select **Approve workflows to run**. GitHub holds CI because a workflow opened the pull request, and drops the held runs after 30 days.
2. Review and merge it like any other change. If `main` already records a later version, close it instead.

## Recovering

- A failed deploy stops at the failing step (the API deploys before the web shell). Re-run the failed job or merge the fix.
- A release stuck as a draft holds no tag. Delete it and start again.
- If `finalize` fails, re-run the failed jobs. It picks up the branch and pull request it already made. If it reports that the branch holds other changes, delete or rename that branch first.
