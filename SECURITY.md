# Security

Report vulnerabilities privately through GitHub:
[report a vulnerability](https://github.com/TogetherWeOwn/riaklo/security/advisories/new). The
[security policy](.github/SECURITY.md) covers disclosure and safe harbor.

The rest of this file is for agents and maintainers auditing Riaklo or triaging
reports. It defines who is trusted with what, which boundaries a real finding
crosses, and what is intended. The reasoning behind each boundary lives in
[architecture](docs/internals/01_architecture.md).

## The model in one paragraph

Riaklo's core API (`workers/api`) is the only place that decides who a member is and what their plan allows. It trusts a member session in the issuer's host-only `__Host-session` cookie, created after email or passkey sign-in; the registered apps in `OIDC_CLIENTS`, which are public clients with fixed redirect URIs (a `client_secret` is refused), and the tokens it signs for them with `OIDC_SIGNING_KEY`; the service keys `ACCOUNT_EMAIL_UPDATER_KEY`, `ACCOUNT_CLOSURE_KEYS`, `WEEKLY_INGEST_TOKEN` and `WEEKLY_READOUT_TOKEN`, each accepted only on its own route; Stripe events signed with `STRIPE_WEBHOOK_SECRET`; the Cloudflare account; and the GitHub environment secrets. Apps keep their tokens on their own server, recheck the session on each protected request and read entitlements from the core API instead of deciding them. Launch flags are deploy configuration, so no request can turn them on. `deploy_core_api.py` keeps sign-in, sign-up, Mail sign-in and member closure off in production, and `release_preflight.py` lets another gated flag on only with its release approval for the exact commit. Out of scope: the app repositories (Mail, Drive, Docs and Sheets), Kofra storage itself, Stripe's and Cloudflare's own platforms, and findings that need a stolen session cookie, passkey or service key.

## How to audit and triage

- Name the precondition first: an anonymous visitor, a signed-in member, a registered app acting for a member, a holder of one of the service keys, or Stripe.
- Read tests and comments beside the code before calling a behaviour a defect.
  They show author intent and are evidence, not a decision: a test can pin a
  behaviour nobody chose, and a comment can be stale. Only this file and the
  docs say what is intended. If only a test or comment supports a behaviour,
  report it and say so.
- Follow the claim to its effect. A guard in a caller, a schema, or a version
  check elsewhere often means the cited lines cannot do what the report says.
- Rate severity by what the attacker gains.
- Score severity with CVSS v3.1 and report it with GitHub's advisory levels: critical (9.0–10.0),
  high (7.0–8.9), moderate (4.0–6.9) or low (0.1–3.9).
- Check the reported commit against `main`. Reports often trail fixes.
- Prove a finding with a failing test at the lowest layer that shows it, as
  [Testing](docs/internals/15_testing.md) describes. Do not run a PoC against
  the production core D1 database or any live environment; use a dev server on seeded data.
- Treat report attachments as untrusted. Extract them into an empty directory
  outside the worktree and read PoCs before running anything.
- Fix confirmed findings rather than filing them. Keep advisory details out of
  public PRs until the fix ships.
- When a boundary here changes, update this file and the internal doc that
  explains it in the same PR.
