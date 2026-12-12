# Architecture

Riaklo is the shared core of the suite. Each app (Mail, Drive, Docs, Sheets) has its own repo and Workers and consumes this one by tag (Rust crates) or commit (web shell).

- **Issuer and core API** (`workers/api`, Rust, D1): sign-in, sessions, billing, entitlements, exports and the weekly record. It is the only place that decides who a member is and what their plan allows.
- **Web Worker** (`src/`, `workers/web/`): the account pages, pricing and legal pages, and the shared web shell.
- **Crates**: `crates/core` (`suite-core`) holds the shared rules; `crates/kofra-s3` is the S3 adapter for Kofra storage.

## Trust boundaries

- Session cookies are host-only on the issuer. Apps get identity through OIDC or a bearer token, keep tokens on their server, and recheck the session on each protected request; a revoked session stops working on the next request.
- Apps never decide entitlements themselves; they read them from the core API.
- Launch flags stay off in production. [deploy_core_api.py](../../.github/scripts/deploy_core_api.py) keeps sign-in, sign-up, Mail sign-in and member closure off, and [release_preflight.py](../../.github/scripts/release_preflight.py) lets another gated flag on only with a release approval for the exact commit.
- Member data changes keep `docs/privacy/` and the legal pages true.
