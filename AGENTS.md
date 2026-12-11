# Riaklo

Riaklo is the shared core of the Riaklo suite. `workers/api/` is the Rust account issuer and core API Worker with its D1 migrations. `src/` and `workers/web/` are the SvelteKit web shell with the legal and pricing pages. `crates/core/` is the `suite-core` crate and `crates/kofra-s3/` is the S3 storage adapter. Docs, Drive and Sheets consume this repo by tag (`suite-core-v*`, `kofra-s3-v*`) and by commit (`suite-web-shell`).

[docs/README.md](docs/README.md) lists every doc. The [glossary](docs/internals/00_glossary.md) defines the domain terms. Say member for a signed-in account holder and operator for staff who use operator endpoints.

## A note from Ricky

I like ambitious ideas, simple systems, and software that feels obvious. Do not preserve complexity just because it already exists. Do not introduce machinery because it looks architecturally impressive. Understand the real constraint, then fight for the smallest model that makes the correct behavior unsurprising.

Channel both "measure twice, cut once" and "yagni". Fight scope creep. Try to honor the dev's intent in both a minimal and realistic fashion.

The rest of this document is meant to help you navigate the codebase and make changes effectively. Think of these instructions less as "hard rules", more as "good defaults". The developer's preferences should be able to override anything here.

Of note: Most Riaklo changes come from AI agents running on a shared machine that also runs other projects' dev servers and agents. Be careful with processes, ports and data that are not yours. When you find a problem, fix its cause instead of working around it, and write code the next agent can read and change safely.

## Production

Every merge to `main` deploys production at once, with no approval or staging step in front of it. A running deploy is never cancelled, so a newer merge waits behind it. Fix forward or merge a revert.

- Member data stays private. A change to member data updates `docs/privacy/` and the legal pages in `src/lib/server/legal/` in the same PR.
- Use synthetic members only. Never sign in to production, call production APIs or copy real member data.
- Other suite repos pin `suite-core-v*` and `kofra-s3-v*` tags. Never move or delete a published tag. Keep `crates/core` and `crates/kofra-s3` backward compatible within a minor version, and ship a change the apps consume as a new tag.
- Accounts, billing and entitlements are decided once, in `workers/api` and `crates/core`. The apps read them and never decide them again.

## Shared machine

- Never `pkill -f`, `pgrep | kill`, or `kill` a PID you found by matching a name, path or worktree string. Your own agent process has this worktree's path in its argv. Kill only a PID you captured at spawn, or the owner of your port from `ss -H -ltnp` after you confirm that `/proc/<pid>/cwd` is your worktree.
- Check that a port is free with `ss -H -ltnp` before you bind it. Never take a port that another process holds.
- Start dev servers and builds from your own shell so they exit with your session. Do not detach them with `systemd-run`, `nohup`, `setsid` or `tmux` unless asked.
- Put an extra `git worktree add` next to this worktree, not in `/tmp`, and remove it when done. Keep plans and scratch files outside the worktree.

## Verifying

- Before you push, run `cargo fmt --check`, `cargo clippy -p <crate> --all-targets -- -D warnings` and `cargo test -p <crate>` for each crate you touched. Do not run workspace-wide checks unless asked. CI runs the full suite.
- Commit a new test only when it clears the keep bar in [15_testing.md](docs/internals/15_testing.md). Zero new tests is a valid outcome.
- Check a user-visible change in a real deployment with the `test-app` skill.

## Changes and PRs

- Pages and saves feel instant. A slower path needs a measured reason in the PR.
- A cost improvement worth doing is done now, even when today's saving is small.
- Before you call user-facing work done, say which of these applied: a new API field with its migration and contract doc, a member-data change with `docs/privacy/` and the legal pages, a crate change with a new tag, or a doc that the change made inaccurate.
- Most code changes need no doc change. Before you write one, read [Writing docs](docs/README.md#writing-docs).
- Default to no comment. Write one only for a constraint, an external quirk or an invariant that the code can't show.
- Read [SECURITY.md](SECURITY.md) before you audit or triage reports. Do not over-index on dev-mode or maintainer-only features.
- Open a PR only when the developer asks. One request is one PR. Follow [the PR template](.github/pull_request_template.md).
- When you babysit a PR, watch it with your forge tooling and end your turn. Verify each bot finding against the source, fix the real ones, and dismiss the rest with a written reason.
- If a rule here fights the task in front of you, say so loudly and get a human sign-off before you break it.

## Rules the checks enforce

You do not need to remember these rules. The check fails, and its message names the fix.

| Rule | Check |
| --- | --- |
| A new migration only adds. A drop or rename carries `-- contract: <release>`. | `check-migrations.cjs`, `Migrations` job |
| An applied migration is never edited, renamed or deleted, and a new one sorts after the last. | `check-migrations.cjs`, `Migrations` job |
| Only `test_site_sweep.py` deletes test-site Workers and D1 databases. | `check-test-site-deletes.sh`, `Migrations` job |
| Sign-in, sign-up, Mail sign-in and member closure stay off in production. | `deploy_core_api.py`, in `Worker sign-in` and the deploy |
| A production `*_ENABLED` flag other than `PRICING_PAGE_ENABLED` needs `<FLAG>_RELEASE_APPROVAL` set to `<sha> <release record>`. | `release_preflight.py`, in `Worker sign-in` and both deploy scripts |
| Only `main`, through its workflow, deploys production. | `deploy-production.yml` and `deploy_core_api.py` |
| A `pull_request` workflow holds no credentials. Only a PR-only job with no credentials picks its runner by expression. | `workflow-policy.test.cjs`, `Lint` job |
| No `unwrap()` and no `unsafe` outside tests. | `[workspace.lints]` in `Cargo.toml`, `Lint` job |
| A shell script does not hide a failed command inside `$(...)`. | `shellcheck -o check-extra-masked-returns`, `Lint` job |
| The API Worker's gzip wasm stays inside `.github/wasm-budget.json`. | `wasm_budget.py check`, `Worker sign-in` job |
| Every page has one Web Analytics beacon, and every error page shows its request ID. | `observability.test.mjs` and `smoke-web.py`, `Web` job |
| WCAG 2.2 AA in light and dark, with a visible keyboard focus. | `a11y.mjs`, `Web` job |
| Mobile Core Web Vitals and route bundles stay inside their budgets. | `mobile-vitals.mjs` and `route-budgets.json`, `Web` job |
| PR evidence is uploaded to GitHub, never committed. | "Reject repository-owned PR assets", `Lint` job |
| Relative doc links and anchors resolve, and no doc cites a line number. | `check-doc-links.cjs`, `Lint` job |
