use serde::Deserialize;
use url::form_urlencoded::Serializer;
use worker::Result;

use super::{Check, Finding, Period};
use crate::billing::{stripe::stripe_id, unavailable, Stripe};

#[derive(Deserialize)]
pub(super) struct InvoiceList {
    data: Vec<Invoice>,
    has_more: bool,
}

#[derive(Deserialize)]
struct Invoice {
    id: String,
    livemode: bool,
    subscription: String,
    currency: String,
    status: Option<String>,
    total: i64,
    amount_paid: u64,
    lines: Lines,
    charge: Option<Charge>,
}

#[derive(Deserialize)]
struct Lines {
    data: Vec<Line>,
    has_more: bool,
}

#[derive(Deserialize)]
struct Line {
    livemode: bool,
    currency: String,
    amount: i64,
    quantity: Option<u64>,
    #[serde(rename = "type")]
    kind: String,
    proration: bool,
    period: LinePeriod,
    price: Option<Price>,
    metadata: Metadata,
}

#[derive(Deserialize)]
struct LinePeriod {
    start: u64,
    end: u64,
}

#[derive(Deserialize)]
struct Price {
    id: String,
    lookup_key: Option<String>,
    livemode: bool,
}

#[derive(Deserialize)]
struct Metadata {
    billing_component: Option<String>,
}

#[derive(Deserialize)]
struct Charge {
    id: String,
    invoice: Option<String>,
    livemode: bool,
    currency: String,
    status: String,
    paid: bool,
    captured: bool,
    amount: u64,
    amount_refunded: u64,
    receipt_url: Option<String>,
}

impl Stripe {
    pub(super) async fn invoices(&self, period: &Period, checked_at: u64) -> Result<InvoiceList> {
        if !stripe_id(&period.subscription, "sub_") || !stripe_id(&period.price_id, "price_") {
            return Err(unavailable());
        }
        let query = Serializer::new(String::new())
            .append_pair("subscription", &period.subscription)
            .append_pair(
                "created[gte]",
                &period.period_start.saturating_sub(86_400).to_string(),
            )
            .append_pair("created[lte]", &checked_at.to_string())
            .append_pair("expand[]", "data.charge")
            .append_pair("limit", "20")
            .finish();
        self.request(&format!("/invoices?{query}"), None).await
    }
}

impl InvoiceList {
    pub(super) fn compare(self, period: &Period, check: &mut Check) {
        if self.has_more
            || self.data.iter().any(|invoice| {
                invoice.livemode
                    || invoice.subscription != period.subscription
                    || !stripe_id(&invoice.id, "in_")
                    || invoice.lines.has_more
            })
        {
            check.findings.insert(Finding::IncompleteStripeData);
            return;
        }

        let mut count = 0;
        for invoice in self.data {
            if invoice.status.as_deref() != Some("void")
                && invoice
                    .lines
                    .data
                    .iter()
                    .any(|line| line.kind == "subscription" && line.period.matches(period))
            {
                count += 1;
                invoice.compare(period, check);
            }
        }
        match count {
            0 => check.findings.insert(Finding::MissingInvoice),
            1 => false,
            _ => check.findings.insert(Finding::DuplicateInvoice),
        };
    }
}

impl Invoice {
    fn compare(&self, period: &Period, check: &mut Check) {
        if self.currency == "usd" {
            check.payments.insert(self.id.clone(), self.amount_paid);
        }
        if self.currency != "usd" || self.status.as_deref() != Some("paid") {
            check.findings.insert(Finding::InvoicePaymentMismatch);
        }
        if self
            .charge
            .as_ref()
            .is_none_or(|charge| !charge.matches(self))
        {
            check.findings.insert(Finding::ReceiptMismatch);
        }

        let (plan_lines, items): (Vec<_>, Vec<_>) = self
            .lines
            .data
            .iter()
            .partition(|line| line.kind == "subscription");
        if !matches!(plan_lines.as_slice(), [line] if line.matches_plan(period)) {
            check.findings.insert(Finding::EntitlementMismatch);
        }
        if let Some(expected) = period.metered_cents {
            let storage_matches = match items.as_slice() {
                [] => expected == 0,
                [line] => {
                    line.kind == "invoiceitem"
                        && line.metadata.billing_component.as_deref() == Some("storage")
                        && line.matches_amount(period, expected)
                }
                _ => false,
            };
            if !storage_matches {
                check.findings.insert(Finding::StorageMismatch);
            }
            let total = period.plan_cents as i64 + expected as i64;
            if self.total != total || self.amount_paid != total as u64 {
                check.findings.insert(Finding::InvoicePaymentMismatch);
            }
        }
    }
}

impl LinePeriod {
    fn matches(&self, period: &Period) -> bool {
        self.start == period.period_start && self.end == period.period_end
    }
}

impl Line {
    fn matches_amount(&self, period: &Period, cents: u64) -> bool {
        !self.livemode
            && !self.proration
            && self.currency == "usd"
            && self.quantity == Some(1)
            && self.amount == cents as i64
            && self.period.matches(period)
    }

    fn matches_plan(&self, period: &Period) -> bool {
        self.matches_amount(period, period.plan_cents)
            && self.price.as_ref().is_some_and(|price| {
                !price.livemode
                    && price.id == period.price_id
                    && price
                        .lookup_key
                        .as_deref()
                        .is_none_or(|key| key == period.plan.key())
            })
    }
}

impl Charge {
    fn matches(&self, invoice: &Invoice) -> bool {
        !self.livemode
            && stripe_id(&self.id, "ch_")
            && self.invoice.as_deref() == Some(&invoice.id)
            && self.currency == "usd"
            && self.status == "succeeded"
            && self.paid
            && self.captured
            && self.amount == invoice.amount_paid
            && self.amount_refunded == 0
            && self
                .receipt_url
                .as_deref()
                .is_some_and(|url| !url.is_empty())
    }
}
