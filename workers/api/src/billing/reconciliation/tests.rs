use serde_json::{json, Value};
use suite_core::billing::{AccountId, BillingPeriod, Catalog, StorageMeter, Subscriptions};

use super::{invoice::InvoiceList, Check, Finding, Period, Plan};

fn period() -> Period {
    let catalog = Catalog::from_json(include_str!(
        "../../../../../crates/core/tests/fixtures/billing-test-mode.json"
    ))
    .unwrap();
    let window = BillingPeriod::new(1_000_000, 3_592_000).unwrap();
    let mut subscriptions = Subscriptions::default();
    Plan::Bundle.add_to(&mut subscriptions);
    let entitlement = catalog.resolve(&subscriptions).unwrap();
    let terms = catalog.storage_terms(&entitlement, Some(10)).unwrap();
    let meter = StorageMeter::new(
        AccountId::new("synthetic"),
        window,
        entitlement.included_storage_bytes + 10_000_000_000,
    );
    Period {
        checkout_id: "checkout".into(),
        subscription: "sub_fixture".into(),
        period_start: window.start(),
        period_end: window.end(),
        plan: Plan::Bundle,
        price_id: "price_bundle".into(),
        plan_cents: entitlement.monthly_cents,
        metered_cents: Some(meter.quote(terms).unwrap().charge_cents),
    }
}

fn invoice(period: &Period) -> Value {
    let storage_cents = period.metered_cents.unwrap();
    let total = period.plan_cents + storage_cents;
    let window = json!({"start": period.period_start, "end": period.period_end});
    json!({
        "id": "in_fixture", "livemode": false, "subscription": "sub_fixture", "status": "paid",
        "currency": "usd", "total": total, "amount_paid": total,
        "lines": {"has_more": false, "data": [{
            "livemode": false, "currency": "usd", "type": "subscription", "proration": false,
            "amount": period.plan_cents, "quantity": 1, "period": window,
            "price": {"id": "price_bundle", "lookup_key": "bundle", "livemode": false}, "metadata": {}
        }, {
            "livemode": false, "currency": "usd", "type": "invoiceitem", "proration": false,
            "amount": storage_cents, "quantity": 1, "period": window,
            "metadata": {"billing_component": "storage"}
        }]},
        "charge": {"id": "ch_fixture", "invoice": "in_fixture", "livemode": false,
            "currency": "usd", "status": "succeeded", "paid": true, "captured": true,
            "amount": total, "amount_refunded": 0, "receipt_url": "https://pay.stripe.com/receipts/example"}
    })
}

fn compare(period: &Period, data: Vec<Value>) -> Check {
    let invoices: InvoiceList =
        serde_json::from_value(json!({"has_more": false, "data": data})).unwrap();
    let mut check = Check::for_period(period);
    invoices.compare(period, &mut check);
    check
}

#[test]
fn a_paid_invoice_and_receipt_match_pinned_entitlements_and_metered_storage() {
    let period = period();
    assert!(period.metered_cents.unwrap() > 0);
    let check = compare(&period, vec![invoice(&period)]);
    assert!(check.findings.is_empty());
    assert_eq!(
        check.payments["in_fixture"],
        period.plan_cents + period.metered_cents.unwrap()
    );
}

#[test]
fn missing_invoice_meter_and_receipt_are_distinct() {
    let mut period = period();
    let mut different_window = invoice(&period);
    different_window["lines"]["data"][0]["period"]["end"] = json!(period.period_end - 1);
    assert_eq!(
        compare(&period, vec![different_window]).findings,
        [Finding::MissingInvoice].into()
    );
    let mut missing_receipt = invoice(&period);
    missing_receipt["charge"]["receipt_url"] = Value::Null;
    period.metered_cents = None;
    assert_eq!(
        compare(&period, vec![missing_receipt]).findings,
        [Finding::MissingMeter, Finding::ReceiptMismatch].into()
    );
}

#[test]
fn duplicate_invoices_and_offsetting_plan_and_usage_errors_are_visible() {
    let period = period();
    let matched = invoice(&period);
    let mut duplicate = matched.clone();
    duplicate["id"] = json!("in_duplicate");
    duplicate["charge"]["invoice"] = json!("in_duplicate");
    assert_eq!(
        compare(&period, vec![matched.clone(), duplicate]).findings,
        [Finding::DuplicateInvoice].into()
    );
    let mut wrong = matched;
    wrong["lines"]["data"][0]["amount"] = json!(period.plan_cents + 1);
    wrong["lines"]["data"][1]["amount"] = json!(period.metered_cents.unwrap() - 1);
    assert_eq!(
        compare(&period, vec![wrong]).findings,
        [Finding::EntitlementMismatch, Finding::StorageMismatch].into()
    );
}

#[test]
fn live_or_truncated_provider_data_cannot_pass_reconciliation() {
    let period = period();
    for (field, value) in [
        ("livemode", json!(true)),
        ("lines", json!({"has_more": true, "data": []})),
    ] {
        let mut invoice = invoice(&period);
        invoice[field] = value;
        let report = compare(&period, vec![invoice]);
        assert_eq!(report.findings, [Finding::IncompleteStripeData].into());
        assert!(report.payments.is_empty());
    }
}
