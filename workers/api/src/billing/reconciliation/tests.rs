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
            "price": {"id": "price_bundle", "lookup_key": "suite_catalog_v2_bundle", "livemode": false}, "metadata": {}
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

fn invoices(data: Vec<Value>) -> InvoiceList {
    serde_json::from_value(json!({"has_more": false, "data": data})).unwrap()
}

fn compare(period: &Period, data: Vec<Value>) -> Check {
    let invoices = invoices(data);
    assert!(invoices.complete_for(&period.subscription));
    let mut check = Check::for_period(period);
    invoices.compare(period, &mut check);
    check
}

#[test]
fn a_paid_invoice_and_receipt_match_pinned_entitlements_and_metered_storage() {
    let period = period();
    assert_eq!(period.metered_cents, Some(50));
    let check = compare(&period, vec![invoice(&period)]);
    assert!(check.findings.is_empty());
}

#[test]
fn storage_matches_on_the_next_renewal_and_unexpected_spend_is_counted() {
    let period = period();
    let mut original = invoice(&period);
    original["lines"]["data"].as_array_mut().unwrap().pop();
    for path in ["total", "amount_paid"] {
        original[path] = json!(period.plan_cents);
    }
    original["charge"]["amount"] = json!(period.plan_cents);

    let mut renewal = invoice(&period);
    renewal["id"] = json!("in_renewal");
    renewal["charge"]["invoice"] = json!("in_renewal");
    renewal["lines"]["data"][0]["period"] =
        json!({"start": period.period_end, "end": period.period_end + 2_592_000});
    let invoices_for_renewal = invoices(vec![original.clone(), renewal.clone()]);
    assert_eq!(
        invoices_for_renewal.unexpected_invoices(
            &[&period],
            period.period_start,
            period.period_end
        ),
        0
    );
    assert!(compare(&period, vec![original.clone(), renewal.clone()])
        .findings
        .is_empty());

    let mut unexpected = original.clone();
    unexpected["id"] = json!("in_extra");
    unexpected["lines"]["data"][0]["proration"] = json!(true);
    unexpected["lines"]["data"][0]["period"]["start"] = json!(period.period_start + 10);
    let all = invoices(vec![original, renewal, unexpected]);
    assert_eq!(
        all.unexpected_invoices(&[&period], period.period_start, period.period_end),
        1
    );
    assert_eq!(
        all.paid_invoices().map(|(_, amount)| amount).sum::<u64>(),
        period.plan_cents * 3 + period.metered_cents.unwrap()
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
        [Finding::DuplicateInvoice, Finding::StorageMismatch].into()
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
        assert!(!invoices(vec![invoice]).complete_for(&period.subscription));
    }
}
