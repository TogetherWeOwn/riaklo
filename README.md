# Riaklo

Riaklo is the shared core of the Riaklo suite: the account issuer and core API Worker (`workers/api/`, Rust) with sign-in, sessions, billing, entitlements and the weekly record; the shared SvelteKit web shell and legal pages (`src/`, served by the web Worker); the `suite-core` crate (`crates/core/`); and the `kofra-s3` storage adapter (`crates/kofra-s3/`). Riaklo Docs, Drive and Sheets pin `suite-core` and `kofra-s3` by tag and `suite-web-shell` by commit.

## Documentation

- [Release runbook](./docs/operations/03_release.md)
- [Shared web shell](./docs/internals/web-shell.md)
- [Signed-in suite v1](./docs/internals/suite-v1.md)
- [Billing test mode](./docs/billing-test-mode.md)
- [Privacy evidence](./docs/privacy/suite-golive-pack.md)

[All docs](./docs/README.md) has the full list.

## Contributing

We have limited review capacity. Small, focused fixes are the most likely to be merged. Features need an approved discussion first.

- Read [CONTRIBUTING.md](./CONTRIBUTING.md) before you report a bug or open a pull request.
- Put feature requests in [Ideas](https://github.com/TogetherWeOwn/riaklo/discussions/categories/ideas).
- Build from source with the [development runbook](./docs/operations/00_development.md#first-checkout). The [architecture overview](./docs/internals/01_architecture.md) explains how it works.

## License

Copyright (c) 2026 TWO Gaming LLC. All rights reserved. No licence is granted to use, copy, modify, or distribute the source code; see [LICENSE](./LICENSE).

## Trademarks

The **Riaklo** name, wordmark, logos, and application icons belong to TWO Gaming LLC. Do not use them in a way that suggests official status, sponsorship, or affiliation. For permission requests or to report impersonation, contact [legal@two.gg](mailto:legal@two.gg).
