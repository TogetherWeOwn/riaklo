# Riaklo

Riaklo is the shared core of the Riaklo suite. `workers/api/` is the Rust account issuer and core API Worker (sign-in, sessions, billing, entitlements, exports, the weekly record) with its D1 migrations; `src/` is the SvelteKit web shell, legal and pricing pages, served by the web Worker (`wrangler.toml`, `workers/web/`); `crates/core/` is the `suite-core` crate and `crates/kofra-s3/` the S3 storage adapter. Docs, Drive and Sheets consume this repo by tag (`suite-core-v*`, `kofra-s3-v*`) and commit (`suite-web-shell`).

## Production facts

- **Deploy path:** every merge to `main` deploys production with no approval, staging or schedule in front of it; `workflow_dispatch` redeploys `main`. [`.github/workflows/deploy-production.yml:19`] `github.ref == 'refs/heads/main'`
- **One deploy at a time:** a running deploy is never cancelled and a newer merge waits behind it. [`.github/workflows/deploy-production.yml:26`] `cancel-in-progress: false`
- **Deadline:** a deploy that runs past 15 minutes fails. [`.github/workflows/deploy-production.yml:21`] `timeout-minutes: 15`
- **Live marker:** a successful deploy posts the `deploy / production` commit status, and release tags only label commits that carry it. [`.github/scripts/check-nightly-release.cjs:6`] `const DEPLOY_STATUS = "deploy / production";`
- **Migrations:** D1 migrations apply in the deploy, so `Check` fails a PR whose migration is not expand/contract safe. [`.github/workflows/ci.yml:60`] `node .github/scripts/check-migrations.cjs`
- **Previews:** the `preview` label deploys a PR's web shell to the workers.dev test site `ts-riaklo-pr<N>`; closing the PR or removing the label deletes it, and a day without a push expires it. [`.github/workflows/preview.yml:75`] `LANE: pr${{ github.event.pull_request.number }}`

## What makes Riaklo special?

- Member data stays private and every member-data change keeps the privacy evidence in `docs/privacy/` true.
- Sign-in, sign-up, paid billing and other launch flags stay off in production until their release approval exists for the exact commit (`.github/scripts/release_preflight.py`).
- **Fast.** Pages and saves feel instant for members. A slower path needs a measured reason in the PR.
- **Cheap to run.** A cost improvement that is worth doing is done now, even when today's saving is small.
- **Accessible.** WCAG 2.2 AA in light and dark, keyboard first.
- **Small Worker.** The API Worker's wasm stays inside `.github/wasm-budget.json`; size is CPU time and money.
- **Measured.** Cloudflare Web Analytics on every page, and a request ID on every error page that the team can look up.

## A note from Ricky

I like ambitious ideas, simple systems, and software that feels obvious. Do not preserve complexity just because it already exists. Do not introduce machinery because it looks architecturally impressive. Understand the real constraint, then fight for the smallest model that makes the correct behavior unsurprising.

Channel both "measure twice, cut once" and "yagni". Fight scope creep. Try to honor the dev's intent in both a minimal and realistic fashion.

The rest of this document is meant to help you navigate the codebase and make changes effectively. Think of these instructions less as "hard rules", more as "good defaults". The developer's preferences should be able to override anything here.

Of note: Most Riaklo changes come from AI agents running on a shared machine that also runs other projects' dev servers and agents. Be careful with processes, ports and data that are not yours. When you find a problem, fix its cause instead of working around it, and write code the next agent can read and change safely.

## Terminology

Say member for a signed-in Riaklo account holder and operator for staff using operator endpoints.
- Domain terms (member, entitlement, issuer, lane, Kofra, release record, weekly record): [00_glossary.md](docs/internals/00_glossary.md).

## The ways to hurt yourself

1. **Killing by pattern.** Never `pkill -f`, `pgrep | kill`, or `kill` a PID you found by matching a name, path, or worktree string. Your own agent process has this worktree's path in its argv, and this machine runs several other dev servers at once. Kill only a PID you captured at spawn, or the owner of your port from `ss -H -ltnp` after confirming `/proc/<pid>/cwd` is your worktree.
1. `wrangler.toml` and `workers/api/wrangler.toml` keep `AUTH_ENABLED`, `SIGNUP_OPEN`, `MAIL_OIDC_ENABLED` and account closure off for production; `deploy_core_api.py` refuses a production config that turns them on.
2. A production flag such as `PAID_BILLING_ENABLED=true` needs `<FLAG>_RELEASE_APPROVAL` set to `<sha> <release record>` for that exact commit.
1. Merging to `main` deploys production at once. Ship a D1 migration as add-only first and drop or rename in a later release (`-- contract: <release>`); there is no staging step to catch a bad one. Fix forward or merge a revert.
3. Other suite repos pin `suite-core-v*` and `kofra-s3-v*` tags: never move or delete a published tag, and keep `crates/core` and `crates/kofra-s3` backward compatible within a minor version.
4. The API Worker has a gzip wasm budget (`.github/wasm-budget.json`); re-measure size and CPU before changing `[profile.release]`.

## Hit every surface

The most common defect in this repo is a change that works on the path you tested and is missing everywhere else. Before calling user-facing work done, walk this list and say which entries applied:

- A new API field lands in `workers/api`, its D1 migration in `workers/api/migrations/`, and the docs in `docs/internals/` that describe the contract.
- A change to member data updates `docs/privacy/` and the legal pages under `src/lib/server/legal/`.
- A change other suite repos consume ships as a new `suite-core-v*` or `kofra-s3-v*` tag.
- **Docs.** Check whether the change makes existing guidance inaccurate. Follow [Documentation](#documentation).

## Dev servers and test data

See [00_development.md](docs/operations/00_development.md) for setup, ports, and seeding. Agent-specific rules:

- **Ports:** other projects' dev servers share this machine. Check a port is free with `ss -H -ltnp` before you bind it, and never take one another process holds.
- **Process lifecycle:** Start dev servers, and builds from your own shell so they exit with your session—never detach with `systemd-run`, `nohup`, `setsid`, or `tmux` unless asked. Stop background tasks with your harness's own stop.
- **Member data:** use synthetic members only. Never sign in to production, call production APIs or copy real member data from a dev session.
- **Extra checkouts:** Put `git worktree add` next to this worktree, not in `/tmp`, and remove it when done.

## Verifying

- Before you push, run `cargo fmt --check`, `cargo clippy -p <crate> --all-targets -- -D warnings`, and `cargo test -p <crate>` for each crate you touched. **Do not run workspace-wide checks** (`cargo clippy --workspace`, `cargo test --workspace`) unless asked—CI owns the full suite.
- Iterate with `cargo test -p <crate> <name>` for one test and `cargo check --workspace --locked` for the type check.
- Proof of a fix is not automatically a permanent test: commit a new test only when it clears the keep bar in [15_testing.md](docs/internals/15_testing.md) (zero new tests is valid, and almost never add a new standalone test file for a single bug fix). Follow [15_testing.md](docs/internals/15_testing.md).
- Give user-visible user-facing changes one integrated pass in a real client: `test-app` (primary agent only; subagents do not launch dev servers). Inspect the rendered result and walk the flow as a user using the feature—checking layout, visual hierarchy, and ergonomics—and fix anything rough until you are satisfied before handing back. Report the lane, the flows you walked, the request IDs the smoke printed, and anything that looked wrong.

## Pull requests

- Never make a PR unless the developer explicitly asks you to do so.
- Conventional commit titles, plain language: `fix(billing): keep the entitlement after a renewal retry`.
- Body: the problem in a sentence or two, then how you fixed it. In Verification, list your proof (including ephemeral repro output or captures); `Tests kept: none` is normal when a fix does not clear the keep bar. End with the model and harness that did the work.
- UI changes need before/after images; motion or timing needs a short video. Upload PR evidence to GitHub—never commit PR-only screenshots or assets.
- One request is one PR. Split only when asked. Outside contributions follow [CONTRIBUTING.md](CONTRIBUTING.md#one-problem).
- When babysitting: watch the PR with your forge tooling and end your turn. Do not poll or sleep. Verify each bot finding against the source, fix real ones, dismiss false positives with a written reason. Stay quiet when nothing is new; stop when bots are green on the latest commit.

## Documentation

Most code changes do not need an internal documentation change. Agents can read the code.

- `docs/internals/` is for architectural decisions and their reasons, constraints that span components, and implementation traps that are hard to discover from the source. Before adding a paragraph, ask what a maintainer would get wrong without it. If reading the relevant code answers the question, leave it out.
- Do not document every feature, enumerate fields, methods, constants, timeouts, or migration numbers, narrate control flow, maintain file catalogs, or append PR summaries. Anything that can drift will drift; types, tests, and code already record the implementation. The glossary defines shared vocabulary; it is not a feature index.
- A local reason the code can't show goes in a short nearby code comment. Use an internal doc when the reasoning crosses boundaries or needs context the code cannot carry well. Link to the relevant source instead of copying it.
- When a documented decision or constraint changes, rewrite or remove the affected text. Do not append another account of the new behavior. A new internal page needs a distinct, durable reason to exist.
- `docs/user/` helps users accomplish tasks in the shipped product's voice, without implementation details or contributor tooling. Focus on what a feature does, how to start, and anything unintuitive—not descriptions of buttons, layouts, or UI tweaks.
- `docs/operations/` holds maintainer setup, release, and debugging runbooks. Keep end-user server instructions in `docs/user/`.

## Plans and work artifacts

- Do not commit implementation plans, research notes, or agent scratch files (keep temporary material outside the worktree).
- Track active maintainer work in its GitHub issue or project item; external proposals belong in Ideas discussions. A merged PR is the implementation record.

## Where code lives

- `workers/api/`: Rust account issuer and core API Worker, D1 migrations, Node test harnesses in `tests/`.
- `src/`: SvelteKit web shell, legal and pricing pages; `workers/web/`: web Worker entry and support intake.
- `crates/core/`: `suite-core` crate (billing, entitlements); `crates/kofra-s3/`: S3 adapter.
- `scripts/`: web deploy, smokes, a11y, vitals, purge proof.
- `.github/scripts/`: core API deploy, release preflight, test-site sweep, wasm budget and cost harnesses.

### Internal docs by area

Read the matching doc before changing code in that area; code review enforces them.

| Area | Read first |
| ---- | ---------- |
| Architecture | [00_glossary.md](docs/internals/00_glossary.md), [01_architecture.md](docs/internals/01_architecture.md) |
| Testing | [15_testing.md](docs/internals/15_testing.md) |
| Sign-in, sessions, closure | [account-sessions.md](docs/internals/account-sessions.md), [mail-issuer.md](docs/internals/mail-issuer.md) |
| Billing and metering | [billing-test-mode.md](docs/billing-test-mode.md), [storage-metering-test-mode.md](docs/internals/storage-metering-test-mode.md) |
| Web shell, legal and pricing | [web-shell.md](docs/internals/web-shell.md), [suite-v1.md](docs/internals/suite-v1.md) |
| Member data | [suite-golive-pack.md](docs/privacy/suite-golive-pack.md) |

## Taste

- Complexity belongs in the core. Accounts, billing and entitlements are decided once in `workers/api` and `crates/core`; the apps read them and never decide them again.
- Inferred types over annotations. `unwrap()` and `unsafe` are the enemy.
- Default to no comment. Write one only for a constraint, external quirk, or invariant the code can't show (1–4 lines max; reviewers enforce this).
- Security matters, but do not over-index on dev-mode or maintainer-only features. Read [SECURITY.md](SECURITY.md) before auditing or triaging reports.
- If a rule here fights the task in front of you, say so loudly and get a human sign-off before breaking it.
