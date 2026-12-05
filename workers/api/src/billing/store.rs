use serde::Deserialize;
use suite_core::billing::{Cycle, Phase};
use worker::{wasm_bindgen::JsValue, D1Database, D1PreparedStatement, Result};

use super::{entitlements::Grant, Plan};

#[derive(Deserialize)]
pub(super) struct Checkout {
    pub id: String,
    pub plan: Plan,
    pub monthly_cents: u64,
    pub expires_at: u64,
    pub stripe_session: Option<String>,
    pub stripe_subscription: Option<String>,
}

#[derive(Deserialize)]
pub(super) struct EntitlementRow {
    #[serde(flatten)]
    pub checkout: Checkout,
    pub entitlement_revision: u32,
    pub active_plan: Option<Plan>,
    pub export_apps: u8,
    #[serde(skip)]
    pub dunning: Option<Dunning>,
}

#[derive(Clone)]
pub(super) struct Dunning {
    pub cycle: Cycle,
    pub phase: Phase,
}

pub(super) struct Store(pub D1Database);

impl Store {
    fn bind(&self, sql: &str, values: &[JsValue]) -> Result<D1PreparedStatement> {
        self.0.prepare(sql).bind(values)
    }

    pub async fn entitlements(&self, issuer: &str, sub: &str) -> Result<Vec<EntitlementRow>> {
        self.bind(
            include_str!("sql/account_entitlements.sql"),
            &[issuer.into(), sub.into()],
        )?
        .all()
        .await?
        .results()
    }

    /// True while the member's account closure is pending. A closing account
    /// must not start or renew a paid plan.
    pub async fn closing(&self, sub: &str) -> Result<bool> {
        let rows = self
            .bind(
                "SELECT 1 AS closing WHERE EXISTS (SELECT 1 FROM account_closure_windows WHERE sub = ?1)
                    OR EXISTS (SELECT 1 FROM account_closures WHERE sub = ?1)",
                &[sub.into()],
            )?
            .all()
            .await?
            .results::<serde_json::Value>()?;
        Ok(!rows.is_empty())
    }

    /// True when the account that owns this checkout is closing.
    pub async fn closing_checkout(&self, checkout: &str) -> Result<bool> {
        let rows = self
            .bind(
                "SELECT 1 AS closing FROM billing_checkouts b WHERE b.id = ?1 AND (
                    EXISTS (SELECT 1 FROM account_closure_windows w WHERE w.sub = b.sub)
                    OR EXISTS (SELECT 1 FROM account_closures c WHERE c.sub = b.sub))",
                &[checkout.into()],
            )?
            .all()
            .await?
            .results::<serde_json::Value>()?;
        Ok(!rows.is_empty())
    }

    pub async fn subscription(&self, issuer: &str, id: &str) -> Result<Option<EntitlementRow>> {
        self.bind(
            "SELECT id, plan, monthly_cents, expires_at, stripe_session, stripe_subscription,
                    entitlement_revision, active_plan, export_apps
             FROM billing_checkouts WHERE issuer = ? AND stripe_subscription = ?",
            &[issuer.into(), id.into()],
        )?
        .first(None)
        .await
    }

    pub async fn received(&self, id: &str) -> Result<bool> {
        Ok(self
            .bind(
                "SELECT id FROM billing_entitlement_events WHERE id = ?",
                &[id.into()],
            )?
            .first::<String>(Some("id"))
            .await?
            .is_some())
    }

    pub async fn apply_entitlement(
        &self,
        row: &EntitlementRow,
        event: Option<&str>,
        grant: Grant,
    ) -> Result<bool> {
        let revision = JsValue::from_f64(f64::from(row.entitlement_revision));
        let mut statements = Vec::with_capacity(2);
        if let Some(event) = event {
            statements.push(self.bind(
                include_str!("sql/record_entitlement_event.sql"),
                &[
                    event.into(),
                    row.checkout.id.as_str().into(),
                    revision.clone(),
                ],
            )?);
        }
        statements.push(self.bind(
            include_str!("sql/update_entitlement.sql"),
            &[
                nullable(event),
                row.checkout.id.as_str().into(),
                revision,
                JsValue::from_f64(if grant.terminal { 1.0 } else { 0.0 }),
                nullable(grant.plan.map(Plan::key)),
                JsValue::from_f64(f64::from(grant.export_apps)),
            ],
        )?);
        let results = self.0.batch(statements).await?;
        Ok(results
            .last()
            .ok_or_else(super::unavailable)?
            .meta()?
            .and_then(|meta| meta.changes)
            == Some(1))
    }

    pub async fn checkout(&self, id: &str, issuer: &str) -> Result<Option<Checkout>> {
        self.bind(
            "SELECT id, plan, monthly_cents, expires_at, stripe_session, stripe_subscription
             FROM billing_checkouts WHERE id = ? AND issuer = ?",
            &[id.into(), issuer.into()],
        )?
        .first(None)
        .await
    }

    pub async fn reserve(
        &self,
        issuer: &str,
        sub: &str,
        plan: Plan,
        cents: u64,
        conflicts: &str,
        expires_at: u64,
    ) -> Result<Option<Checkout>> {
        // Test the pending slot and paid plan overlap in the same write transaction.
        self.bind(
            "INSERT INTO billing_checkouts (id, issuer, sub, plan, monthly_cents, expires_at)
             SELECT ?, ?, ?, ?, ?, ?
             WHERE NOT EXISTS (
                 SELECT 1 FROM billing_checkouts WHERE issuer = ? AND sub = ?
                   AND (state = 'pending' OR (state = 'paid'
                     AND instr(?, '|' || COALESCE(active_plan, plan) || '|') > 0))
             ) RETURNING id, plan, monthly_cents, expires_at, stripe_session, stripe_subscription",
            &[
                crate::auth::random_token()?.into(),
                issuer.into(),
                sub.into(),
                plan.key().into(),
                JsValue::from_f64(cents as f64),
                JsValue::from_f64(expires_at as f64),
                issuer.into(),
                sub.into(),
                conflicts.into(),
            ],
        )?
        .first(None)
        .await
    }

    pub async fn attach(&self, id: &str, session: &str, now: u64) -> Result<bool> {
        Ok(self
            .bind(
                "UPDATE billing_checkouts SET stripe_session = ?
                 WHERE id = ? AND state = 'pending' AND expires_at > ?
                   AND (stripe_session IS NULL OR stripe_session = ?)
                 RETURNING id",
                &[
                    session.into(),
                    id.into(),
                    JsValue::from_f64(now as f64),
                    session.into(),
                ],
            )?
            .first::<String>(Some("id"))
            .await?
            .is_some())
    }

    pub async fn fulfill(&self, id: &str, session: &str, subscription: &str) -> Result<bool> {
        // The Checkout Session is the idempotency key across both repeat
        // deliveries and distinct Stripe events for the same payment.
        Ok(self
            .bind(
                include_str!("sql/fulfill.sql"),
                &[
                    subscription.into(),
                    id.into(),
                    session.into(),
                    subscription.into(),
                ],
            )?
            .first::<String>(Some("id"))
            .await?
            .is_some())
    }

    pub async fn close(&self, checkout: &Checkout) -> Result<()> {
        // Compare the observed IDs. A concurrent attachment or payment must win
        // over cleanup based on an earlier state.
        self.bind(
            "UPDATE billing_checkouts SET state = 'closed'
             WHERE id = ? AND stripe_session IS ? AND stripe_subscription IS ?",
            &[
                checkout.id.as_str().into(),
                nullable(checkout.stripe_session.as_deref()),
                nullable(checkout.stripe_subscription.as_deref()),
            ],
        )?
        .run()
        .await?;
        Ok(())
    }
}

fn nullable(value: Option<&str>) -> JsValue {
    value.map_or(JsValue::NULL, JsValue::from_str)
}
