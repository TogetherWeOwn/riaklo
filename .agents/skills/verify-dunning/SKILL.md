---
name: verify-dunning
description: Formally verify Riaklo billing dunning cycle transitions around floor_at and multi-plan notice and access agreement. Use when changing Cycle transitions, dunning SQL statements, or entitlement View dunning selection.
---

# Verify billing dunning

Check three user-facing promises whenever a change touches failed-renewal dunning or multi-plan entitlement views.

1. A stale paid invoice never reopens a recovered cycle or crosses `floor_at` into a newer failed-renewal cycle under delayed, duplicate, or reordered webhook deliveries. User harm is an immediate read-only downgrade or account suspension for an invoice the member already paid.
2. Replayed floor payments and unrelated older payments never advance `first_failed_at` past recorded unpaid debt, and an older payment arriving during a status-only cycle never discards a newer invoice failure predating that payment. User harm is restored access on a lapsed subscription or a cycle that stays open after the newer invoice is paid.
3. `View` access and `View` dunning notice always agree on every multi-plan account, and a second launched paid plan suppresses suspended access and lapsed notices. User harm is contradictory billing copy or blocked uploads while another plan is paid.

## Covered code and drift check

This verification covers these files and symbols and stays synced to the last commit that modified `.agents/skills/verify-dunning/`.

- `crates/core/src/billing/dunning.rs` (`Slot`, `Cycle::failed`, `Cycle::status_only`, `Cycle::paid`, `Cycle::closed`, `Cycle::close_before`, `DunningPolicy::notice_for_open`, `DunningPolicy::notice`)
- `workers/api/src/billing/dunning/mod.rs` (`Dunning::open`, `Dunning::notice`, `active_notice`, `attach`, `Billing::apply_dunning`, `Billing::cycle`, `Billing::record_cycle`)
- `workers/api/src/billing/entitlements.rs` (`View::from_rows`, `View::access`)
- `workers/api/src/billing/dunning/upsert_cycle.sql` and `workers/api/src/billing/dunning/record_event.sql`

Check whether covered code changed after the last commit touching `.agents/skills/verify-dunning/` before trusting an earlier pass.

```sh
base=$(git log -1 --format=%H -- .agents/skills/verify-dunning/)
git log "${base:?}..HEAD" -- \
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

3. For Worker integration changes, rebuild `workers/api` with `worker-build --release . --locked`, run `python3 -B .github/scripts/wasm_budget.py check`, and run the offline local `workerd` journey test `WRANGLER_SEND_METRICS=false node --test --test-name-pattern "failed-renewal" tests/auth.test.mjs` inside `workers/api`.

## Interpret failures

- If `/statechart` reports an invariant violation, replay the numbered counterexample step by step against `Cycle` in `crates/core/src/billing/dunning.rs` and `workers/api/tests/dunning-store.test.mjs`.
- If the real Rust code accepts the same failing sequence, treat it as a product bug and fix `Cycle` or `View`. Never weaken an invariant to make the check pass.
- If a step in the counterexample cannot happen in Rust, the model drifted from the code. Update `DunningCycle.tla` to match the real atomic steps in `Cycle`.

## Update after intended changes

1. Update `DunningCycle.tla` so each action matches one atomic `Cycle` transition and each invariant states the intended promise.
2. Re-run `/statechart` and the `t3-route` Rust and SQLite checks.
3. Introduce a scratch regression in `crates/core/src/billing/dunning.rs`, confirm the checks catch it, and revert the scratch edit.
4. Commit the updated files under `.agents/skills/verify-dunning/` with or after the covered code change once both match, so the drift check advances to that commit on `main` even after a squash merge. Use `/maintain-formal-verification-skill` to reconcile drift after merges that skipped this check.

## Bounds and exclusions

- `DunningCycle.tla` checks three renewal invoices (`inZ`, `inA`, `inB`) across three bounded modes covering settled-floor replays after pruning, three unpaid failures with a delayed older payment, and a status-only cycle with an older payment preceding a newer failure (339 distinct states, 2,061 steps, 7 declared invariants plus TLC's built-in `NoDeadlock` check).
- `exhaustive_model_check_three_invoices_around_floor_at` checks the real Rust `Cycle` transitions across all three modes, `not_before` values `0` and `3`, immediate duplicate idempotency, and post-retention replay safety.
- `workers/api/tests/dunning-store.test.mjs` checks all 720 delivery permutations of the settled-floor three-invoice events, post-pruning replays, delayed older payments, status-only ordering, and version races against `migrations/0012` and `0013`, `upsert_cycle.sql`, and `record_event.sql` in SQLite.
- `workers/api/tests/dunning-journey.mjs` checks the compiled wasm Worker in local `workerd` against local D1 for active and withdrawn-plan (`active_plan = NULL`) suspension retention and status-only recovery.
- Single-row schema limits are proven by `single_row_schema_makes_paid_in_a_and_unpaid_in_a_histories_indistinguishable` and `status_only_schema_makes_stale_and_newer_failure_histories_indistinguishable`. The single `billing_dunning` row cannot distinguish two-invoice `(A, B)` from three-invoice `(Z, unpaid A, B)` before a delayed older payment arrives, nor can a `status_only` row without an invoice ID distinguish an older invoice payment from a newer invoice failure predating that payment. `Cycle::paid` therefore never guesses invoice identity from timestamps. Supporting per-invoice grace adjustment or status-only stale filtering requires a future additive table keyed by `(checkout_id, invoice_id)` storing each invoice's failure and payment timestamps, plus recording Stripe's `latest_invoice` ID on `status_only`.
- These checks do not cover live Stripe API calls, Cloudflare D1 replication, or Worker wall-clock skew beyond `CLOCK_SKEW`.
