---
name: verify-dunning
description: Formally verify Riaklo billing dunning cycle transitions around floor_at and multi-plan notice and access agreement. Use when changing Cycle transitions, dunning SQL statements, or entitlement View dunning selection.
---

# Verify billing dunning

Check two user-facing promises whenever a change touches failed-renewal dunning or multi-plan entitlement views.

1. A stale paid invoice never reopens a recovered cycle or crosses `floor_at` into a newer failed-renewal cycle under delayed, duplicate, or reordered webhook deliveries. User harm is an immediate read-only downgrade or account suspension for an invoice the member already paid.
2. `View` access and `View` dunning notice always agree on every multi-plan account, and a second launched paid plan suppresses suspended access and lapsed notices. User harm is contradictory billing copy or blocked uploads while another plan is paid.

## Covered code and sync commit

This verification matches commit `4772a29329dfa15ddede46ae85fcb8d425d167d2` across these files and symbols.

- `crates/core/src/billing/dunning.rs` (`Slot`, `Cycle::failed`, `Cycle::status_only`, `Cycle::paid`, `Cycle::closed`, `Cycle::close_before`, `DunningPolicy::notice_for_open`, `DunningPolicy::notice`)
- `workers/api/src/billing/dunning/mod.rs` (`Dunning::open`, `Dunning::notice`, `active_notice`, `attach`, `Billing::apply_dunning`, `Billing::cycle`, `Billing::record_cycle`)
- `workers/api/src/billing/entitlements.rs` (`View::from_rows`, `View::access`)
- `workers/api/src/billing/dunning/upsert_cycle.sql` and `workers/api/src/billing/dunning/record_event.sql`

Check whether covered code changed after commit `4772a29329dfa15ddede46ae85fcb8d425d167d2` before trusting an earlier pass.

```sh
git log 4772a29329dfa15ddede46ae85fcb8d425d167d2..HEAD -- \
	crates/core/src/billing/dunning.rs \
	workers/api/src/billing/dunning/ \
	workers/api/src/billing/entitlements.rs
```

## Run the checks

1. Run the pstack `/statechart` skill on the TLA+ spec in `.agents/skills/verify-dunning/model/DunningCycle.tla`, using `.agents/skills/verify-dunning/model/DunningCycle.cfg` and `.agents/skills/verify-dunning/model/DunningCycle.view.mjs`. Write output to a scratch directory outside the checkout.
2. Run the offline Rust state-space and multi-plan checks and the local SQLite permutation fixture through `t3-route`:

```sh
t3-route run dunning-verify --task dunning-verify -- bash -c \
	'cargo test --workspace --locked -- billing::dunning && node --test workers/api/tests/dunning-store.test.mjs'
```

## Interpret failures

- If `/statechart` reports an invariant violation, replay the numbered counterexample step by step against `Cycle` in `crates/core/src/billing/dunning.rs` and `workers/api/tests/dunning-store.test.mjs`.
- If the real Rust code accepts the same failing sequence, treat it as a product bug and fix `Cycle` or `View`. Never weaken an invariant to make the check pass.
- If a step in the counterexample cannot happen in Rust, the model drifted from the code. Update `DunningCycle.tla` to match the real atomic steps in `Cycle`.

## Update after intended changes

1. Update `DunningCycle.tla` so each action matches one atomic `Cycle` transition and each invariant states the intended promise.
2. Re-run `/statechart` and the `t3-route` Rust and SQLite checks.
3. Introduce a scratch regression in `crates/core/src/billing/dunning.rs`, confirm the checks catch it, and revert the scratch edit.
4. Move the sync commit in this file forward only after both the model and code match at the new commit. Use `/maintain-formal-verification-skill` to reconcile drift after merges that skipped this check.

## Bounds and exclusions

- `DunningCycle.tla` checks two renewal invoices (`in1` created at 1, failing at 1 and 2, paid at 2; `in2` created at 4, failing at 4, `status_only` at 5, paid at 4) across all delivery orders and receipt-deduped replays (262 states).
- `exhaustive_model_check_delayed_duplicate_and_reordered_events_around_floor_at` checks the real Rust `Cycle` transitions for `not_before` values `0` and `3`, immediate duplicate idempotency, and post-retention replay safety.
- `workers/api/tests/dunning-store.test.mjs` checks all 720 delivery permutations, immediate replays, and version races against real `migrations/0012` and `0013`, `upsert_cycle.sql`, and `record_event.sql` in SQLite.
- These checks do not cover live Stripe API calls, Cloudflare D1 replication, Worker wall-clock skew beyond `CLOCK_SKEW`, or a cross-cycle inversion where `invoice.paid` for cycle 2 arrives while cycle 1 is still open and before both cycle 1 payment and cycle 2 failure (bounded by the single-row `billing_dunning` schema and the policy that `Cycle::closed` does not advance a recovered clock).
