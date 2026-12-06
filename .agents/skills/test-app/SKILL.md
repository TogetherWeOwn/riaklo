---
name: test-app
description: Use when a change to Riaklo must be checked in a real deployment, not only by unit tests.
---

Run the `Test site` workflow with a lane key and the CI run that built the change (see [docs/internals/web-shell.md](../../../docs/internals/web-shell.md) and [docs/internals/suite-v1.md](../../../docs/internals/suite-v1.md#synthetic-test-site)). It deploys an isolated workers.dev lane, smoke-tests it and deletes it. Use synthetic members only and record the request IDs the smoke prints.
