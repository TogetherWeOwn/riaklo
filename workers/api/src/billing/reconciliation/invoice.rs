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
    pub(super) async fn invoices(
        &self,
        subscription: &str,
        earliest_start: u64,
        checked_at: u64,
    ) -> Result<InvoiceList> {
        if !stripe_id(subscription, "sub_") {
            return Err(unavailable());
        }
        let query = Serializer::new(String::new())
            .append_pair("subscription", subscription)
            .append_pair(
                "created[gte]",
                &earliest_start.saturating_sub(86_400).to_string(),
            )
            .append_pair("created[lte]", &checked_at.to_string())
            .append_pair("expand[]", "data.charge")
            .append_pair("limit", "20")
            .finish();
        self.request(&format!("/invoices?{query}"), None).await
    }
}

impl InvoiceList {
    pub(super) fn complete_for(&self, subscription: &str) -> bool {
        !self.has_more
            && self.data.iter().all(|invoice| {
                !invoice.livemode
                    && invoice.subscription == subscription
                    && stripe_id(&invoice.id, "in_")
                    && !invoice.lines.has_more
            })
    }

    fn active_invoices(&self) -> impl Iterator<Item = &Invoice> {
        self.data
            .iter()
            .filter(|invoice| invoice.status.as_deref() != Some("void"))
    }

    pub(super) fn paid_invoices(&self) -> impl Iterator<Item = (String, u64)> + '_ {
        self.active_invoices()
            .filter(|invoice| invoice.currency == "usd" && invoice.amount_paid > 0)
            .map(|invoice| (invoice.id.clone(), invoice.amount_paid))
    }

    pub(super) fn unexpected_invoices(
        &self,
        periods: &[&Period],
        earliest_start: u64,
        closed_through: u64,
    ) -> usize {
        self.active_invoices()
            .filter(|invoice| {
                let lines = &invoice.lines.data;
                let expected =
                    |line: &Line| periods.iter().any(|period| line.period.matches(period));
                let relevant = lines
                    .iter()
                    .any(|line| (line.is_plan() || line.is_storage()) && expected(line));
                let unknown_storage = lines.iter().any(|line| {
                    line.is_storage() && line.period.end > earliest_start && !expected(line)
                });
                // A normal advance renewal may precede the next closed window's input.
                let advance_renewal = lines.iter().filter(|line| line.is_plan()).count() == 1
                    && lines.iter().all(Line::valid_component)
                    && lines
                        .iter()
                        .any(|line| line.is_plan() && line.period.end > closed_through);
                unknown_storage || (!relevant && !advance_renewal)
            })
            .count()
    }

    pub(super) fn compare(&self, period: &Period, check: &mut Check) {
        let mut plan_invoices = 0;
        let mut storage_lines = Vec::new();
        // Stripe charges the plan in advance. A settled storage line for this
        // period may be on that invoice, a renewal, or another linked invoice.
        for invoice in self.active_invoices() {
            let (plan, storage): (Vec<_>, Vec<_>) = invoice
                .lines
                .data
                .iter()
                .filter(|line| (line.is_plan() || line.is_storage()) && line.period.matches(period))
                .partition(|line| line.is_plan());
            if !plan.is_empty() {
                plan_invoices += 1;
                if !matches!(plan.as_slice(), [line] if line.matches_plan(period)) {
                    check.findings.insert(Finding::EntitlementMismatch);
                }
            }
            if !plan.is_empty() || !storage.is_empty() {
                invoice.check_payment(check);
                storage_lines.extend(storage);
            }
        }
        if plan_invoices == 0 {
            check.findings.insert(Finding::MissingInvoice);
        }
        if plan_invoices > 1 {
            check.findings.insert(Finding::DuplicateInvoice);
        }
        if let Some(expected) = period.metered_cents {
            let storage_matches = match storage_lines.as_slice() {
                [] => expected == 0,
                [line] => line.valid_component() && line.amount == expected as i64,
                _ => false,
            };
            if !storage_matches {
                check.findings.insert(Finding::StorageMismatch);
            }
        }
    }
}

impl Invoice {
    fn check_payment(&self, check: &mut Check) {
        let line_total = self.lines.data.iter().try_fold(0i64, |total, line| {
            if line.valid_component() {
                total.checked_add(line.amount)
            } else {
                None
            }
        });
        if self.currency != "usd"
            || self.status.as_deref() != Some("paid")
            || line_total != Some(self.total)
            || u64::try_from(self.total).ok() != Some(self.amount_paid)
            || self.lines.data.iter().filter(|line| line.is_plan()).count() > 1
        {
            check.findings.insert(Finding::InvoicePaymentMismatch);
        }
        if self
            .charge
            .as_ref()
            .is_none_or(|charge| !charge.matches(self))
        {
            check.findings.insert(Finding::ReceiptMismatch);
        }
    }
}

impl LinePeriod {
    fn matches(&self, period: &Period) -> bool {
        self.start == period.period_start && self.end == period.period_end
    }
}

impl Line {
    fn is_plan(&self) -> bool {
        self.kind == "subscription"
    }

    fn is_storage(&self) -> bool {
        self.kind == "invoiceitem" && self.metadata.billing_component.as_deref() == Some("storage")
    }

    fn valid_component(&self) -> bool {
        !self.livemode
            && !self.proration
            && self.currency == "usd"
            && self.quantity == Some(1)
            && self.amount >= 0
            && (self.is_storage()
                || self.is_plan()
                    && self
                        .price
                        .as_ref()
                        .is_some_and(|price| !price.livemode && stripe_id(&price.id, "price_")))
    }

    fn matches_plan(&self, period: &Period) -> bool {
        self.valid_component()
            && self.amount == period.plan_cents as i64
            && self.price.as_ref().is_some_and(|price| {
                price.id == period.price_id
                    && price
                        .lookup_key
                        .as_deref()
                        .is_none_or(|key| period.plan.matches_price_key(key))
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
