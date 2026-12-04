use serde::Deserialize;
use worker::{wasm_bindgen::JsValue, D1Database, D1PreparedStatement, Result};

use super::Plan;

#[derive(Deserialize)]
pub(super) struct Checkout {
    pub id: String,
    pub plan: Plan,
    pub monthly_cents: u64,
    pub expires_at: u64,
    pub stripe_session: Option<String>,
    pub stripe_subscription: Option<String>,
}

pub(super) struct Store(pub D1Database);

impl Store {
    fn bind(&self, sql: &str, values: &[JsValue]) -> Result<D1PreparedStatement> {
        self.0.prepare(sql).bind(values)
    }

    pub async fn checkouts(&self, issuer: &str, sub: &str) -> Result<Vec<Checkout>> {
        self.bind(
            "SELECT id, plan, monthly_cents, expires_at, stripe_session, stripe_subscription
             FROM billing_checkouts WHERE issuer = ? AND sub = ? AND state != 'closed'",
            &[issuer.into(), sub.into()],
        )?
        .all()
        .await?
        .results()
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
                   AND (state = 'pending' OR (state = 'paid' AND instr(?, '|' || plan || '|') > 0))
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
