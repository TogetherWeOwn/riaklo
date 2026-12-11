# Riaklo docs

## Using Riaklo

- [What Riaklo is](./user/README.md)
- [Getting started](./user/install.md)
- [FAQ](./user/faq.md)

---

## Working on Riaklo

Start with the [development runbook](./operations/00_development.md),
[contribution policy](../CONTRIBUTING.md), and [trademark policy](../README.md#trademarks).

Internal docs preserve architectural decisions, trust boundaries, conventions, and cross-cutting
traps that the source alone does not explain. Most code changes do not need an internal
documentation update. Follow the [documentation rules](../AGENTS.md#documentation) before adding
anything.

### Internals (in reading order)

- [00 · Glossary](./internals/00_glossary.md)
- [01 · Architecture](./internals/01_architecture.md)
- [15 · Testing](./internals/15_testing.md)
- [17 · Scripts](./internals/17_scripts.md)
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
