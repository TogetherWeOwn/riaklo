# Riaklo docs

## Using Riaklo

- [What Riaklo is](./user/README.md)
- [Getting started](./user/install.md)
- [FAQ](./user/faq.md)

---

## Working on Riaklo

Start with the [development runbook](./operations/00_development.md),
[contribution policy](../CONTRIBUTING.md), and [trademark policy](../README.md#trademarks).

### Internals (in reading order)

- [00 · Glossary](./internals/00_glossary.md)
- [01 · Architecture](./internals/01_architecture.md)
- [15 · Testing](./internals/15_testing.md)
- [Shared web shell](./internals/web-shell.md)
- [Signed-in suite v1](./internals/suite-v1.md)
- [Account sessions and closure](./internals/account-sessions.md)
- [Mail issuer](./internals/mail-issuer.md)
- [Storage metering test mode](./internals/storage-metering-test-mode.md)
- [Billing test mode](./billing-test-mode.md)
- [Privacy evidence pack](./privacy/suite-golive-pack.md)

### Runbooks

- [00 · Development and local builds](./operations/00_development.md)
- [03 · Release](./operations/03_release.md)
- [Restore the core D1 database](./operations/d1-restore.md)
- [Weekly infrastructure cost report](./operations/cost-report.md)
- [Weekly record and readout](./operations/weekly-readout.md)
- [Support reports](./operations/support-intake.md)
- [Incomplete Drive uploads](./operations/kofra-multipart-retention.md)
- [Docs and Sheets member beta rehearsal](./operations/docs-sheets-beta-rehearsal.md)
- [Docs and Sheets Kofra rehearsal](./operations/docs-sheets-kofra-rehearsal.md)

## Writing docs

Most code changes need no doc change. Agents can read the code.

- `docs/internals/` holds architectural decisions and their reasons, constraints that span components, and traps the source does not reveal. Before you add a paragraph, ask what a maintainer would get wrong without it. If reading the code answers the question, leave it out.
- Do not document every feature, enumerate fields, methods, constants, timeouts or migration numbers, narrate control flow, keep file catalogs or append PR summaries. Anything that can drift will drift. The glossary defines shared words and is not a feature index.
- A local reason that the code can't show goes in a short comment beside that code.
- When a documented decision changes, rewrite or remove the old text. Do not append a second account. A new internal page needs a distinct, durable reason to exist.
- `docs/user/` helps members do things, in the product's voice, with no implementation details or contributor tooling. Say what a feature does, how to start, and what is unintuitive.
- `docs/operations/` holds maintainer setup, release and debugging runbooks.
- Track active maintainer work in its GitHub issue or project item. External proposals belong in Ideas discussions. A merged PR is the implementation record.
