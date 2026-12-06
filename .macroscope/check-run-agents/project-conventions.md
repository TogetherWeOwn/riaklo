---
title: Project Conventions
model: gpt-6-1-sol
reasoning: low
input: incremental
tools:
  - browse_code
  - modify_pr
include:
  - "**/*.rs"
  - "src/**"
  - "workers/web/**"
  - "workers/api/src/**"
exclude:
  - "**/tests/**"
requires:
  - Check
maxBudgetPerRun: 5
maxBudgetPerPR: 25
conclusion: neutral
showToolCalls: true
---

# Project conventions review

- `AUTH_ENABLED`, `SIGNUP_OPEN`, `MAIL_OIDC_ENABLED` and account closure stay off in production configs; a launch flag turns on only with its release approval for that commit.
- A published `suite-core-v*` or `kofra-s3-v*` tag never moves, and the crates stay backward compatible within a minor version.
- A change to member data updates `docs/privacy/` and the legal pages in the same PR.
- A schema change is a new numbered migration; an applied migration is never edited.
- Tokens, session cookies and storage credentials stay on the server; none reaches browser code.
- Every error page and error response carries a request ID, and every page loads Cloudflare Web Analytics.
- Tests and fixtures use synthetic members only.
- No `unwrap()` or `unsafe` in non-test Rust.
