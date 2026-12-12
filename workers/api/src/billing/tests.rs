use futures_util::FutureExt;
use suite_core::billing::{BillingPeriod, StorageEvent, StorageMeter};

use super::*;

const GIGABYTE: u64 = 1_000_000_000;

fn catalog() -> Catalog {
    Catalog::from_json(include_str!(
        "../../../../crates/core/tests/fixtures/billing-test-mode.json"
    ))
    .unwrap()
}

#[test]
fn signed_webhooks_use_original_bytes_and_bounded_timestamps() {
    let secret = "whsec_fixture";
    let header = "t=1760000000,v1=67cc76971aa1080e5675205eb5ce9566b2008ba89b74d437fb925453f483d194";
    let body = br#"{"type":"checkout.session.completed","livemode":false}"#;
    let now = 1760000000;
    assert!(stripe::valid_signature(secret, header, body, now));
    assert!(stripe::valid_signature(
        secret,
        &format!("v0=old,v1=unrecognized,{header}"),
        body,
        now + 300,
    ));
    assert!(!stripe::valid_signature(secret, header, body, now + 301));
    assert!(!stripe::valid_signature(secret, header, body, now - 301));
    assert!(!stripe::valid_signature(secret, header, b"{}", now));
    assert!(!stripe::valid_signature("wrong", header, body, now));
    assert!(!stripe::valid_signature(
        secret,
        &format!("{header},t={now}"),
        body,
        now
    ));
}

#[test]
fn billing_test_routes_open_only_on_a_test_site_or_localhost() {
    let origin = |url: &str| test_issuer_origin(&url::Url::parse(url).unwrap());
    assert!(origin("https://ts-pr1-api.acct.workers.dev"));
    assert!(origin("https://localhost:8787"));
    for other in [
        "https://account.riaklo.com",
        "https://suite-core-api.acct.workers.dev",
        "https://ts-pr1-api.acct.workers.dev:8443",
        "https://ts-pr1-api.workers.dev.example.test",
        "https://a.ts-pr1-api.acct.workers.dev",
    ] {
        assert!(!origin(other), "{other}");
    }
}

#[test]
fn a_write_that_keeps_losing_its_race_fails_so_stripe_redelivers() {
    let mut attempts = 0;
    let lost = until_written(async || {
        attempts += 1;
        Ok(None::<()>)
    })
    .now_or_never()
    .unwrap();
    assert!(lost.is_err());
    assert_eq!(attempts, WRITE_RETRIES);

    let mut attempts = 0;
    let won = until_written(async || {
        attempts += 1;
        Ok((attempts == WRITE_RETRIES).then_some("written"))
    })
    .now_or_never()
    .unwrap();
    assert_eq!(won.ok(), Some("written"));
}

#[test]
fn checkout_takes_only_a_plan_and_uses_launched_offers() {
    let catalog = catalog();
    assert!(serde_json::from_str::<CheckoutRequest>(r#"{"plan":"drive","amount":1}"#).is_err());
    assert!(
        serde_json::from_str::<CheckoutRequest>(r#"{"plan":"drive","sub":"another"}"#).is_err()
    );
    assert!(serde_json::from_str::<CheckoutRequest>(r#"{"plan":"drive_evaluation"}"#).is_err());
    let drive = Plan::Drive.entitlements(&catalog).unwrap();
    let bundle = Plan::Bundle.entitlements(&catalog).unwrap();
    assert_eq!(drive.monthly_cents, catalog.standalone.drive.monthly_cents);
    assert_eq!(drive.apps, [App::Drive].into());
    assert_eq!(bundle.monthly_cents, catalog.bundle.offer.monthly_cents);
    assert_eq!(bundle.apps, [App::Drive].into());
    assert_eq!(
        bundle.included_storage_bytes,
        catalog.bundle.offer.storage_gb * GIGABYTE
    );
    assert!(Plan::Mail.entitlements(&catalog).is_none());
    assert_eq!(Plan::Bundle.conflicts(&catalog, &bundle), "|drive|bundle|");
}

#[test]
fn checkout_sessions_must_match_the_booked_amount_and_test_mode() {
    let checkout = Checkout {
        id: "local-reference".into(),
        plan: Plan::Drive,
        monthly_cents: 740,
        expires_at: 1760000000,
        stripe_session: Some("cs_test_fixture".into()),
        stripe_subscription: None,
    };
    let mut session: Session = serde_json::from_value(json!({
        "id": "cs_test_fixture", "client_reference_id": checkout.id,
        "livemode": false, "mode": "subscription", "status": "complete",
        "payment_status": "paid", "currency": "usd", "amount_total": 740,
        "subscription": "sub_fixture"
    }))
    .unwrap();
    assert!(session.matches(&checkout));
    session.amount_total = Some(1);
    assert!(!session.matches(&checkout));
    session.amount_total = Some(740);
    session.livemode = true;
    assert!(!session.matches(&checkout));
    session.livemode = false;
    session.status = "open".into();
    session.url = Some("https://checkout.stripe.com/g/pay/cs_test_fixture#fixture".into());
    assert!(session.open_url().is_some());
    session.url = Some("https://not-stripe.example.test/g/pay/cs_test_fixture".into());
    assert!(session.open_url().is_none());
    session.id = "cs_test_other".into();
    assert!(!session.matches(&checkout));
}

#[test]
fn metering_uses_one_allowance_for_each_oidc_account() {
    let catalog = catalog();
    let issuer = "https://issuer.example.test";
    let sub = "account-subject";
    let id = AccountId::from_oidc(issuer, sub);
    assert_eq!(
        id.as_str(),
        "c31ed1eb4966c113df3040ba1e2ccca31497af44a9c9dbf8cb10b5c60b668fe2"
    );
    assert!(id != AccountId::from_oidc("https://other.example.test", sub));
    assert!(id != AccountId::from_oidc(issuer, "another-subject"));

    let bundle = Plan::Bundle.entitlements(&catalog).unwrap();
    let included = bundle.included_storage_bytes;
    let terms = catalog.storage_terms(&bundle, Some(4)).unwrap();
    let start = 1_767_225_600;
    let days = 30 * 86_400;
    let period = BillingPeriod::new(start, start + days).unwrap();
    let mut meter = StorageMeter::new(id.clone(), period, included);
    assert!(meter.account_id() == &id);
    let snapshot = || StorageEvent {
        id: "retained-bytes-1".into(),
        at: start + days / 2,
        sequence: 0,
        total_bytes: included + 12 * GIGABYTE,
    };
    assert!(meter.record(snapshot()).unwrap());
    assert!(!meter.record(snapshot()).unwrap());
    let usage = meter.quote(terms).unwrap();
    assert_eq!(
        usage.overage_byte_seconds,
        6 * period.gb_month_byte_seconds()
    );
    assert_eq!(usage.charge_cents, 10);
}
