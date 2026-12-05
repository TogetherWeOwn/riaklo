use serde::Deserialize;
use suite_core::billing::BillingPeriod;
use worker::{wasm_bindgen::JsValue, D1Database, D1PreparedStatement, Result};

use super::SnapshotInput;

pub(super) struct Ledger<'a>(pub &'a D1Database);

#[derive(Deserialize)]
pub(super) struct Snapshot {
    pub id: String,
    pub captured_at: u64,
    pub sequence: u32,
    pub total_bytes: u64,
}

#[derive(Deserialize)]
pub(super) struct Consent {
    pub quote_id: String,
    pub quote_expires_at: u64,
    pub plans: String,
    pub snapshot_count: u32,
    pub included_bytes: u64,
    pub extra_gb: u64,
    pub rate_microusd: u64,
    pub accepted_at: Option<u64>,
}

impl Ledger<'_> {
    fn bind(&self, sql: &str, values: &[JsValue]) -> Result<D1PreparedStatement> {
        self.0.prepare(sql).bind(values)
    }

    pub async fn record(&self, period: BillingPeriod, input: &SnapshotInput) -> Result<bool> {
        Ok(self
            .bind(
                include_str!("record.sql"),
                &[
                    input.subject.as_str().into(),
                    number(period.start()),
                    input.id.as_str().into(),
                    number(input.at),
                    number(input.sequence.into()),
                    number(input.total_bytes),
                ],
            )?
            .first::<String>(Some("id"))
            .await?
            .is_some())
    }

    pub async fn snapshots(&self, sub: &str, period: BillingPeriod) -> Result<Vec<Snapshot>> {
        self.bind(
            "SELECT id, captured_at, sequence, total_bytes FROM billing_storage_snapshots
             WHERE sub = ? AND period_start = ? ORDER BY sequence",
            &[sub.into(), number(period.start())],
        )?
        .all()
        .await?
        .results()
    }

    pub async fn retained_bytes(&self, sub: &str, period: BillingPeriod) -> Result<Option<u64>> {
        self.bind(
            "SELECT total_bytes FROM billing_storage_snapshots
             WHERE sub = ? AND period_start = ? ORDER BY sequence DESC LIMIT 1",
            &[sub.into(), number(period.start())],
        )?
        .first(Some("total_bytes"))
        .await
    }

    pub async fn consent(&self, sub: &str, period: BillingPeriod) -> Result<Option<Consent>> {
        self.bind(
            "SELECT quote_id, quote_expires_at, plans, snapshot_count, included_bytes, extra_gb,
                    rate_microusd, accepted_at FROM billing_storage_opt_ins
             WHERE sub = ? AND period_start = ?",
            &[sub.into(), number(period.start())],
        )?
        .first(None)
        .await
    }

    pub async fn save_quote(
        &self,
        sub: &str,
        period: BillingPeriod,
        quote: &Consent,
        quoted_at: u64,
        projected_charge_cents: u64,
    ) -> Result<bool> {
        Ok(self
            .bind(
                include_str!("save_quote.sql"),
                &[
                    sub.into(),
                    number(period.start()),
                    quote.quote_id.as_str().into(),
                    number(quoted_at),
                    number(quote.quote_expires_at),
                    quote.plans.as_str().into(),
                    number(quote.snapshot_count.into()),
                    number(quote.included_bytes),
                    number(quote.extra_gb),
                    number(quote.rate_microusd),
                    number(projected_charge_cents),
                ],
            )?
            .first::<String>(Some("quote_id"))
            .await?
            .is_some())
    }

    pub async fn activate(
        &self,
        sub: &str,
        period: BillingPeriod,
        quote: &Consent,
        issuer: &str,
        now: u64,
    ) -> Result<Option<u64>> {
        self.bind(
            include_str!("activate.sql"),
            &[
                sub.into(),
                number(period.start()),
                quote.quote_id.as_str().into(),
                issuer.into(),
                number(now),
            ],
        )?
        .first(Some("accepted_at"))
        .await
    }
}

fn number(value: u64) -> JsValue {
    JsValue::from_f64(value as f64)
}
