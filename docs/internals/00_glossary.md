# Glossary

- **Member** — a signed-in Riaklo account holder.
- **Operator** — staff using operator endpoints.
- **Issuer** — the account Worker (`workers/api`) that signs members in and issues sessions and tokens to the suite apps.
- **Entitlement** — what a member's plan allows: apps, the storage allowance and exports.
- **Plan** — a suite bundle or a single app, bought by a member; storage across apps is pay-as-you-go.
- **Lane** — an isolated workers.dev test site, named by its lane key.
- **Kofra** — the S3-compatible storage behind the suite, reached through `crates/kofra-s3`.
- **Release record** — the approval reference set in `<FLAG>_RELEASE_APPROVAL` that lets one launch flag turn on for one commit.
- **Weekly record** — the aggregate counters and plain-text readout described in [weekly-readout.md](../operations/weekly-readout.md).
