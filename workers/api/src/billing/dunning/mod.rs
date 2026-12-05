//! Failed-renewal handling (Stripe test mode). Dormant unless `BILLING_DUNNING_ENABLED`
//! is `true` on a synthetic test site.
//!
//! `invoice.payment_failed` opens a cycle and `invoice.paid` closes it. The policy in
//! `suite_core::billing` turns the cycle's age into full, read-only or suspended
//! access. Exports stay available in every phase.

use serde::Deserialize;
use suite_core::billing::{Access, AccountId, Catalog, Cycle, CycleState, DunningPolicy, Notice};
use suite_core::billing::{Phase, Transition, UNKNOWN_INVOICE};
use worker::{wasm_bindgen::JsValue, Env, Response, Result};

use super::{
    entitlements::View,
    store::{Dunning, EntitlementRow},
    stripe::{stripe_id, Event},
    unavailable, Billing,
};

const MAX_ATTEMPTS: u64 = 100;
const CLOCK_SKEW: u64 = 300;
const WRITE_RETRIES: usize = 3;
/// Stripe redelivers for 3 days. Receipts older than this are pruned.
const RECEIPT_RETENTION: u64 = 14 * 86_400;

pub(super) fn enabled(env: &Env) -> bool {
    env.var("BILLING_DUNNING_ENABLED")
        .is_ok_and(|value| value.to_string() == "true")
}

#[derive(Deserialize)]
struct CycleRow {
    checkout_id: String,
    state: CycleState,
    invoice_id: String,
    first_failed_at: u64,
    last_failed_at: u64,
    last_event_at: u64,
    attempts: u32,
    recovered_at: Option<u64>,
    version: u64,
}

impl CycleRow {
    fn cycle(self) -> (Cycle, u64) {
        (
            Cycle {
                state: self.state,
                invoice: self.invoice_id,
                first_failed_at: self.first_failed_at,
                last_failed_at: self.last_failed_at,
                last_event_at: self.last_event_at,
                attempts: self.attempts,
                recovered_at: self.recovered_at,
            },
            self.version,
        )
    }
}

fn number(value: u64) -> JsValue {
    JsValue::from_f64(value as f64)
}

fn rank(access: Access) -> u8 {
    match access {
        Access::Full => 0,
        Access::ReadOnly => 1,
        Access::Suspended => 2,
    }
}

/// The strictest access among the account's open cycles. A lapsed cycle has already
/// withdrawn its own plan, so it restricts the account only when no other plan is paid.
pub(super) fn access(rows: &[EntitlementRow]) -> Option<Access> {
    let healthy = rows.iter().any(|row| row.active_plan.is_some());
    rows.iter()
        .filter_map(|row| row.dunning.as_ref())
        .map(|dunning| dunning.phase.access())
        .filter(|&access| access != Access::Suspended || !healthy)
        .max_by_key(|&access| rank(access))
}

/// The notice for the strictest open cycle, oldest first on a tie.
fn notice_for(rows: &[EntitlementRow], now: u64, request_id: &str) -> Option<Notice> {
    rows.iter()
        .filter_map(|row| row.dunning.as_ref())
        .max_by_key(|dunning| {
            (
                rank(dunning.phase.access()),
                u64::MAX - dunning.cycle.first_failed_at,
            )
        })
        .and_then(|dunning| DunningPolicy::default().notice(&dunning.cycle, now, request_id))
}

enum Kind {
    Failed,
    Paid,
}

impl Billing<'_> {
    pub(super) fn dunning_enabled(&self) -> bool {
        enabled(self.env)
    }

    /// Build the entitlement view with the member's failed-renewal notice, if any.
    pub(super) fn entitlement_view<'a>(
        &self,
        account: &'a AccountId,
        catalog: &Catalog,
        rows: &[EntitlementRow],
    ) -> Result<View<'a>> {
        let mut view = View::from_rows(account, catalog, rows)?;
        view.dunning = self.dunning_notice(rows);
        Ok(view)
    }

    fn dunning_notice(&self, rows: &[EntitlementRow]) -> Option<Notice> {
        notice_for(rows, super::now(), self.request_id)
    }

    /// Mark open cycles on the account and withdraw plans whose cycle has lapsed.
    pub(super) async fn apply_dunning(
        &self,
        sub: &str,
        mut rows: Vec<EntitlementRow>,
    ) -> Result<Vec<EntitlementRow>> {
        if !self.dunning_enabled() || rows.is_empty() {
            return Ok(rows);
        }
        let open = self
            .db
            .0
            .prepare(
                "SELECT d.checkout_id, d.state, d.invoice_id, d.first_failed_at, d.last_failed_at,
                        d.last_event_at, d.attempts, d.recovered_at, d.version
                 FROM billing_dunning d JOIN billing_checkouts c ON c.id = d.checkout_id
                 WHERE c.issuer = ?1 AND c.sub = ?2 AND d.state = 'open'",
            )
            .bind(&[self.issuer.as_str().into(), sub.into()])?
            .all()
            .await?
            .results::<CycleRow>()?;
        let policy = DunningPolicy::default();
        let current = super::now();
        for record in open {
            let checkout = record.checkout_id.clone();
            let (cycle, _) = record.cycle();
            let Some(row) = rows.iter_mut().find(|row| row.checkout.id == checkout) else {
                continue;
            };
            let phase = policy.phase(cycle.first_failed_at, current);
            if phase == Phase::Lapsed {
                row.active_plan = None;
            }
            row.dunning = Some(Dunning { cycle, phase });
        }
        Ok(rows)
    }

    /// Whether a past-due subscription keeps its plan: only until its cycle lapses. A
    /// subscription that is past due with no open cycle (the failure event is late or
    /// was missed) opens one now, so full access always has a deadline.
    pub(super) async fn dunning_keeps_plan(&self, row: &EntitlementRow) -> Result<bool> {
        if !self.dunning_enabled() || row.active_plan.is_none() {
            return Ok(false);
        }
        let policy = DunningPolicy::default();
        for _ in 0..WRITE_RETRIES {
            let previous = self.cycle(&row.checkout.id).await?;
            let current = super::now();
            if let Some((cycle, _)) = previous
                .as_ref()
                .filter(|(cycle, _)| cycle.state == CycleState::Open)
            {
                return Ok(cycle.phase(&policy, current) != Some(Phase::Lapsed));
            }
            // Never earlier than the stored cycle's clock, so the open always applies.
            let opened = current.max(
                previous
                    .as_ref()
                    .map_or(0, |(cycle, _)| cycle.last_event_at),
            );
            let Transition::Apply(cycle) = Cycle::failed(
                previous.as_ref().map(|(cycle, _)| cycle),
                UNKNOWN_INVOICE,
                opened,
                1,
            ) else {
                return Err(unavailable());
            };
            let version = previous.as_ref().map_or(0, |(_, version)| *version);
            let results = self
                .db
                .0
                .batch(vec![self.upsert_statement(
                    &row.checkout.id,
                    &cycle,
                    "reconciled",
                    version,
                )?])
                .await?;
            let changed = results
                .last()
                .ok_or_else(unavailable)?
                .meta()?
                .and_then(|meta| meta.changes);
            if changed == Some(1) {
                return Ok(true);
            }
        }
        Err(unavailable())
    }

    /// The subscription is active again or has ended, whatever order Stripe's events
    /// arrived in. Close its cycle so a stale one cannot restrict the account.
    pub(super) async fn dunning_close(&self, checkout: &str) -> Result<()> {
        if !self.dunning_enabled() {
            return Ok(());
        }
        for _ in 0..WRITE_RETRIES {
            let previous = self.cycle(checkout).await?;
            let Transition::Apply(cycle) =
                Cycle::closed(previous.as_ref().map(|(cycle, _)| cycle), super::now())
            else {
                return Ok(());
            };
            let version = previous.as_ref().map_or(0, |(_, version)| *version);
            let results = self
                .db
                .0
                .batch(vec![self.upsert_statement(
                    checkout,
                    &cycle,
                    "reconciled",
                    version,
                )?])
                .await?;
            let changed = results
                .last()
                .ok_or_else(unavailable)?
                .meta()?
                .and_then(|meta| meta.changes);
            if changed == Some(1) {
                return Ok(());
            }
        }
        Err(unavailable())
    }

    fn upsert_statement(
        &self,
        checkout: &str,
        cycle: &Cycle,
        event_id: &str,
        version: u64,
    ) -> Result<worker::D1PreparedStatement> {
        self.db.0.prepare(include_str!("upsert_cycle.sql")).bind(&[
            checkout.into(),
            match cycle.state {
                CycleState::Open => "open",
                CycleState::Recovered => "recovered",
            }
            .into(),
            cycle.invoice.as_str().into(),
            number(cycle.first_failed_at),
            number(cycle.last_failed_at),
            number(cycle.last_event_at),
            event_id.into(),
            number(u64::from(cycle.attempts)),
            cycle.recovered_at.map_or(JsValue::NULL, number),
            self.request_id.into(),
            number(version),
        ])
    }

    async fn cycle(&self, checkout: &str) -> Result<Option<(Cycle, u64)>> {
        Ok(self
            .db
            .0
            .prepare(
                "SELECT checkout_id, state, invoice_id, first_failed_at, last_failed_at,
                        last_event_at, attempts, recovered_at, version
                 FROM billing_dunning WHERE checkout_id = ?",
            )
            .bind(&[checkout.into()])?
            .first::<CycleRow>(None)
            .await?
            .map(CycleRow::cycle))
    }

    /// Handle `invoice.payment_failed` and `invoice.paid`. Returns an error response, or
    /// `None` when the event was recorded or does not concern a linked subscription.
    pub(super) async fn dunning_event(&self, event: &Event) -> Result<Option<Response>> {
        let kind = match event.kind.as_str() {
            "invoice.payment_failed" => Kind::Failed,
            "invoice.paid" => Kind::Paid,
            _ => return Ok(None),
        };
        let object = &event.data.object;
        if object["livemode"].as_bool() != Some(false) {
            return self.error("test_mode_required", 400).map(Some);
        }
        // Standalone invoices have no subscription in the pinned Stripe version.
        if object["subscription"].is_null() {
            return Ok(None);
        }
        let (Some(subscription), Some(invoice)) = (
            object["subscription"]
                .as_str()
                .filter(|id| stripe_id(id, "sub_")),
            object["id"].as_str().filter(|id| stripe_id(id, "in_")),
        ) else {
            return self.error("invalid_invoice_event", 400).map(Some);
        };
        let Some(created) = event
            .created
            .filter(|&created| created > 0 && created <= super::now() + CLOCK_SKEW)
        else {
            return self.error("invalid_event", 400).map(Some);
        };
        // Only a failed renewal takes access away: not a first charge, a plan change or a
        // one-off invoice.
        if matches!(kind, Kind::Failed) && object["billing_reason"] != "subscription_cycle" {
            return Ok(None);
        }
        let attempts = object["attempt_count"].as_u64().unwrap_or(1);
        if attempts > MAX_ATTEMPTS {
            return self.error("invalid_invoice_event", 400).map(Some);
        }
        let Some(row) = self.db.subscription(&self.issuer, subscription).await? else {
            return Ok(None);
        };
        self.record_cycle(
            &row.checkout.id,
            event,
            &kind,
            invoice,
            created,
            attempts as u32,
        )
        .await?;
        Ok(None)
    }

    async fn record_cycle(
        &self,
        checkout: &str,
        event: &Event,
        kind: &Kind,
        invoice: &str,
        created: u64,
        attempts: u32,
    ) -> Result<()> {
        for _ in 0..WRITE_RETRIES {
            let seen = self
                .db
                .0
                .prepare("SELECT id FROM billing_dunning_events WHERE id = ?")
                .bind(&[event.id.as_str().into()])?
                .first::<String>(Some("id"))
                .await?;
            if seen.is_some() {
                return Ok(());
            }
            let previous = self.cycle(checkout).await?;
            let transition = match kind {
                Kind::Failed => Cycle::failed(
                    previous.as_ref().map(|(cycle, _)| cycle),
                    invoice,
                    created,
                    attempts,
                ),
                Kind::Paid => {
                    Cycle::paid(previous.as_ref().map(|(cycle, _)| cycle), invoice, created)
                }
            };
            let applied = matches!(transition, Transition::Apply(_));
            let mut statements = Vec::with_capacity(3);
            statements.push(
                self.db
                    .0
                    .prepare("DELETE FROM billing_dunning_events WHERE received_at < ?")
                    .bind(&[number(super::now().saturating_sub(RECEIPT_RETENTION))])?,
            );
            let version = previous.as_ref().map_or(0, |(_, version)| *version);
            if let Transition::Apply(cycle) = &transition {
                statements.push(self.upsert_statement(
                    checkout,
                    cycle,
                    event.id.as_str(),
                    version,
                )?);
            }
            statements.push(self.db.0.prepare(include_str!("record_event.sql")).bind(&[
                event.id.as_str().into(),
                checkout.into(),
                event.kind.as_str().into(),
                number(created),
                number(super::now()),
                self.request_id.into(),
                number(u64::from(applied)),
                number(version),
            ])?);
            let results = self.db.0.batch(statements).await?;
            // The event row is only written when its cycle write won, so a lost race
            // leaves no receipt and the next pass reads the newer cycle.
            let recorded = results
                .last()
                .ok_or_else(unavailable)?
                .meta()?
                .and_then(|meta| meta.changes)
                == Some(1);
            if recorded {
                return Ok(());
            }
        }
        // Leave the delivery unrecorded so Stripe retries it.
        Err(unavailable())
    }
}

#[cfg(test)]
mod tests;
