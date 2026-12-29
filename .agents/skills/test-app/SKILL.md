---
name: test-app
description: Use when a change to Riaklo must be checked in a real deployment, not only by unit tests.
---

Run the `Test site` workflow from `main` with a lane key and the CI run that built the change (see [docs/internals/web-shell.md](../../../docs/internals/web-shell.md#isolated-test-sites) and [docs/internals/suite-v1.md](../../../docs/internals/suite-v1.md#synthetic-test-site)). It deploys an isolated workers.dev lane, smoke-tests it and deletes it. For a same-repository PR's web shell, the `preview` label deploys `ts-riaklo-pr<N>` instead and comments its URL.

Use synthetic members only. Open the rendered pages and walk the changed flow as a member would.
