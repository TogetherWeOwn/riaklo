mod invoice;

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};
use worker::{wasm_bindgen::JsValue, Env, Method, Request, RequestInit, Result};

use super::{now, stripe::Event, unavailable, Billing, Plan};

const LOOKBACK: u64 = 30 * 86_400;
const SETTLEMENT_GRACE: u64 = 2 * 3600;
const MAX_PERIODS: usize = 20;

#[derive(Deserialize)]
struct Period {
    checkout_id: String,
    subscription: String,
    period_start: u64,
    period_end: u64,
    plan: Plan,
    price_id: String,
    plan_cents: u64,
    metered_cents: Option<u64>,
}

#[derive(Clone, Copy, Debug, Ord, PartialOrd, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Finding {
    MissingMeter,
    MissingInvoice,
    DuplicateInvoice,
    EntitlementMismatch,
    StorageMismatch,
    InvoicePaymentMismatch,
    ReceiptMismatch,
    UnexpectedInvoice,
    IncompleteStripeData,
    StripeUnavailable,
}

#[derive(Default)]
struct Check {
    findings: BTreeSet<Finding>,
}

impl Check {
    fn for_period(period: &Period) -> Self {
        let mut check = Self::default();
        if period.metered_cents.is_none() {
            check.findings.insert(Finding::MissingMeter);
        }
        check
    }
}

#[derive(Deserialize, Serialize)]
struct Audit {
    repeated_events: u64,
    out_of_order_events: u64,
}

#[derive(Serialize)]
struct Summary<'a> {
    event: &'static str,
    request_id: &'a str,
    checked_at: u64,
    periods: usize,
    findings: BTreeMap<Finding, usize>,
    incomplete_run: bool,
    paid_cents: u64,
    spend_limit_cents: u64,
    spend_limit_exceeded: bool,
    audit: Audit,
}

pub(super) fn enabled(env: &Env) -> bool {
    env.var("BILLING_RECON_TEST_ENABLED")
        .is_ok_and(|value| value.to_string() == "true")
}

impl Billing<'_> {
    pub(super) async fn audit_delivery(
        &self,
        event: &Event,
        subscription: &str,
        object: &str,
    ) -> Result<()> {
        if enabled(self.env) {
            let created = event
                .created
                .filter(|&created| created > 0 && created <= now() + 300)
                .ok_or_else(unavailable)?;
            self.db
                .0
                .prepare(include_str!("record_delivery.sql"))
                .bind(&[
                    event.id.as_str().into(),
                    self.issuer.as_str().into(),
                    subscription.into(),
                    object.into(),
                    event.kind.as_str().into(),
                    number(created),
                    number(now()),
                ])?
                .run()
                .await?;
        }
        Ok(())
    }

    async fn reconcile_invoices(&self, checked_at: u64) -> Result<()> {
        let closed_through = checked_at.saturating_sub(SETTLEMENT_GRACE);
        let spend_limit_cents = self
            .env
            .var("BILLING_RECON_SPEND_LIMIT_CENTS")?
            .to_string()
            .parse::<u64>()
            .map_err(|_| unavailable())?;
        let mut periods = self
            .db
            .0
            .prepare(
                "SELECT p.checkout_id, c.stripe_subscription AS subscription, p.period_start,
                        p.period_end, p.plan, p.price_id, p.plan_cents, p.metered_cents
                 FROM billing_recon_periods p JOIN billing_checkouts c ON c.id = p.checkout_id
                 WHERE c.issuer = ?1 AND c.stripe_subscription IS NOT NULL
                   AND p.period_end BETWEEN ?2 AND ?3
                 ORDER BY p.period_end DESC, p.checkout_id, p.period_start LIMIT ?4",
            )
            .bind(&[
                self.issuer.as_str().into(),
                number(checked_at.saturating_sub(LOOKBACK)),
                number(closed_through),
                number(MAX_PERIODS as u64 + 1),
            ])?
            .all()
            .await?
            .results::<Period>()?;
        let incomplete_run = periods.len() > MAX_PERIODS;
        periods.truncate(MAX_PERIODS);
        let mut subscriptions = BTreeMap::<&str, Vec<&Period>>::new();
        for period in &periods {
            subscriptions
                .entry(&period.subscription)
                .or_default()
                .push(period);
        }

        let mut findings = BTreeMap::new();
        let mut updates = Vec::with_capacity(periods.len());
        let mut payments = BTreeMap::new();
        for (subscription, windows) in subscriptions {
            let earliest_start = windows
                .iter()
                .map(|period| period.period_start)
                .min()
                .ok_or_else(unavailable)?;
            let invoices = match self
                .stripe
                .invoices(subscription, earliest_start, checked_at)
                .await
            {
                Ok(invoices) if invoices.complete_for(subscription) => Ok(invoices),
                Ok(_) => Err(Finding::IncompleteStripeData),
                Err(_) => Err(Finding::StripeUnavailable),
            };
            if let Ok(invoices) = &invoices {
                payments.extend(invoices.paid_invoices());
                let unexpected =
                    invoices.unexpected_invoices(&windows, earliest_start, closed_through);
                if unexpected > 0 {
                    *findings.entry(Finding::UnexpectedInvoice).or_insert(0) += unexpected;
                }
            }
            for period in windows {
                let mut check = Check::for_period(period);
                match &invoices {
                    Ok(invoices) => invoices.compare(period, &mut check),
                    Err(finding) => {
                        check.findings.insert(*finding);
                    }
                }
                let period_findings = serde_json::to_string(&check.findings)?;
                updates.push(
                    self.db
                        .0
                        .prepare(
                            "UPDATE billing_recon_periods SET checked_at = ?1, findings = ?2
                         WHERE checkout_id = ?3 AND period_start = ?4
                           AND (checked_at IS NULL OR checked_at <= ?1)",
                        )
                        .bind(&[
                            number(checked_at),
                            period_findings.into(),
                            period.checkout_id.as_str().into(),
                            number(period.period_start),
                        ])?,
                );
                for finding in check.findings {
                    *findings.entry(finding).or_insert(0) += 1;
                }
            }
        }
        if !updates.is_empty() {
            self.db.0.batch(updates).await?;
        }
        let paid_cents = payments.values().copied().fold(0, u64::saturating_add);
        let audit = self
            .db
            .0
            .prepare(
                "SELECT COUNT(*) FILTER (WHERE e.deliveries > 1) AS repeated_events,
                    COUNT(*) FILTER (WHERE e.out_of_order = 1) AS out_of_order_events
             FROM billing_recon_events e JOIN billing_checkouts c ON c.id = e.checkout_id
             WHERE c.issuer = ?1 AND e.last_received BETWEEN ?2 AND ?3",
            )
            .bind(&[
                self.issuer.as_str().into(),
                number(checked_at.saturating_sub(86_400)),
                number(checked_at),
            ])?
            .first(None)
            .await?
            .ok_or_else(unavailable)?;
        let summary = Summary {
            event: "billing_reconciliation",
            request_id: self.request_id,
            checked_at,
            periods: periods.len(),
            findings,
            incomplete_run,
            paid_cents,
            spend_limit_cents,
            spend_limit_exceeded: paid_cents > spend_limit_cents,
            audit,
        };
        self.report(&summary).await
    }

    async fn report(&self, summary: &Summary<'_>) -> Result<()> {
        let payload = serde_json::to_string(summary)?;
        if summary.findings.is_empty() && !summary.incomplete_run && !summary.spend_limit_exceeded {
            worker::console_log!("{payload}");
            return Ok(());
        }
        worker::console_error!("{payload}");
        let mut init = RequestInit::new();
        init.with_method(Method::Post)
            .with_body(Some(JsValue::from_str(&payload)));
        init.headers.set("Content-Type", "application/json")?;
        let request = Request::new_with_init("https://billing-alerts.internal/", &init)?;
        let response = self
            .env
            .service("BILLING_RECON_ALERTS")?
            .fetch_request(request)
            .await?;
        if !(200..300).contains(&response.status_code()) {
            return Err(unavailable());
        }
        Ok(())
    }
}

pub(super) async fn run(env: &Env, checked_at: u64, request_id: &str) -> Result<()> {
    if enabled(env) {
        let issuer = super::test_issuer(env)?.ok_or_else(unavailable)?;
        Billing::new(env, &issuer, request_id)?
            .reconcile_invoices(checked_at)
            .await?;
    }
    Ok(())
}

fn number(value: u64) -> JsValue {
    JsValue::from_f64(value as f64)
}

#[cfg(test)]
mod tests;
