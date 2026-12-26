use super::*;
use futures_executor::block_on;

const DAY: u64 = 86_400;
const GB: u64 = BYTES_PER_GB;
const TEST_CONFIG: &str = include_str!("../../tests/fixtures/billing-test-mode.json");

fn catalog() -> Catalog {
    Catalog::from_json(TEST_CONFIG).unwrap()
}

fn period(days: u64) -> BillingPeriod {
    BillingPeriod::new(DAY, (1 + days) * DAY).unwrap()
}

fn event(id: &str, at: u64, sequence: u64, gb: u64) -> StorageEvent {
    StorageEvent {
        id: id.into(),
        at,
        sequence,
        total_bytes: gb * GB,
    }
}

#[test]
fn configured_offers_and_launch_access() {
    let catalog = catalog();
    let evaluation = catalog
        .resolve(&Subscriptions {
            drive_evaluation: true,
            ..Subscriptions::default()
        })
        .unwrap();
    assert_eq!(evaluation.apps, [App::Drive].into());
    assert_eq!(evaluation.included_storage_bytes, 5 * GB);
    assert_eq!(evaluation.monthly_cents, 0);

    for (app, cents, gb) in [
        (App::Drive, 600, 100),
        (App::Docs, 500, 10),
        (App::Sheets, 500, 10),
        (App::Mail, 600, 25),
    ] {
        let offer = catalog.standalone_offer(app);
        assert_eq!((offer.monthly_cents, offer.storage_gb), (cents, gb));
    }
    assert_eq!(
        catalog.resolve(&Subscriptions {
            standalone: [App::Docs].into(),
            ..Subscriptions::default()
        }),
        Err(BillingError::AppUnavailable(App::Docs)),
    );

    let bundle = catalog
        .resolve(&Subscriptions {
            bundle: true,
            ..Subscriptions::default()
        })
        .unwrap();
    assert_eq!(bundle.apps, [App::Drive].into());
    assert_eq!(bundle.included_storage_bytes, 250 * GB);
    assert_eq!(bundle.monthly_cents, 1_200);
}

#[test]
fn standalone_allowances_add_and_bundle_supersedes_overlapping_offers() {
    let mut catalog = catalog();
    catalog
        .launched_apps
        .extend([App::Docs, App::Sheets, App::Mail]);
    let mut subscriptions = Subscriptions {
        drive_evaluation: true,
        standalone: [App::Drive, App::Docs, App::Sheets, App::Mail].into(),
        bundle: false,
    };

    let standalone = catalog.resolve(&subscriptions).unwrap();
    let all_apps = [App::Drive, App::Docs, App::Sheets, App::Mail].into();
    assert_eq!(standalone.apps, all_apps);
    assert_eq!(standalone.included_storage_bytes, 145 * GB);
    assert_eq!(standalone.monthly_cents, 2_200);

    subscriptions.bundle = true;
    let bundle = catalog.resolve(&subscriptions).unwrap();
    assert_eq!(bundle.apps, all_apps);
    assert_eq!(bundle.included_storage_bytes, 275 * GB);
    assert_eq!(bundle.monthly_cents, 1_800);
}

#[test]
fn meter_integrates_out_of_order_balances_and_applies_one_shared_allowance() {
    let catalog = catalog();
    let evaluation = catalog
        .resolve(&Subscriptions {
            drive_evaluation: true,
            ..Subscriptions::default()
        })
        .unwrap();
    let terms = catalog.storage_terms(&evaluation, Some(10)).unwrap();
    let month = period(30);
    let mut meter = StorageMeter::new(AccountId::new("synthetic"), month, 2 * GB);
    meter.record(event("delete", 21 * DAY, 0, 7)).unwrap();
    meter.record(event("upload", 11 * DAY, 0, 9)).unwrap();

    let usage = meter.quote(terms).unwrap();
    assert_eq!(usage.stored_byte_seconds, 180 * u128::from(GB * DAY));
    assert_eq!(
        usage.overage_byte_seconds,
        2 * month.gb_month_byte_seconds()
    );
    assert_eq!(usage.charge_cents, 10);
}

#[test]
fn accepted_cap_bounds_the_write_limit_and_the_charge_for_each_interval() {
    let catalog = catalog();
    let entitlements = catalog
        .resolve(&Subscriptions {
            bundle: true,
            ..Subscriptions::default()
        })
        .unwrap();
    let month = period(28);
    let mut meter = StorageMeter::new(AccountId::new("synthetic"), month, 254 * GB);
    meter.record(event("delete", 15 * DAY, 0, 250)).unwrap();

    let disabled = catalog.storage_terms(&entitlements, None).unwrap();
    assert_eq!(disabled.storage_limit_bytes(), 250 * GB);
    assert!(disabled.allows_write(250 * GB));
    assert!(!disabled.allows_write(250 * GB + 1));
    let usage = meter.quote(disabled).unwrap();
    assert_eq!(
        usage.overage_byte_seconds,
        2 * month.gb_month_byte_seconds()
    );
    assert_eq!(usage.charge_cents, 0);

    let capped = catalog.storage_terms(&entitlements, Some(2)).unwrap();
    assert_eq!(capped.storage_limit_bytes(), 252 * GB);
    assert!(capped.allows_write(252 * GB));
    assert!(!capped.allows_write(252 * GB + 1));
    assert_eq!(meter.quote(capped).unwrap().charge_cents, 5);
}

#[test]
fn repriced_standalones_share_one_cap_and_one_arrears_charge() {
    let mut catalog = catalog();
    catalog.launched_apps.extend([App::Docs, App::Sheets]);
    let mut subscriptions = Subscriptions {
        standalone: [App::Drive, App::Docs, App::Sheets].into(),
        ..Subscriptions::default()
    };
    let standalone = catalog.resolve(&subscriptions).unwrap();
    assert_eq!(standalone.included_storage_bytes, 120 * GB);
    assert_eq!(standalone.monthly_cents, 1_600);

    let included = catalog.storage_terms(&standalone, None).unwrap();
    assert!(!included.allows_write(120 * GB + 1));
    let capped = catalog.storage_terms(&standalone, Some(3)).unwrap();
    assert!(capped.allows_write(123 * GB));
    assert!(!capped.allows_write(123 * GB + 1));

    let month = period(30);
    let mut meter = StorageMeter::new(AccountId::new("synthetic"), month, 125 * GB);
    meter.record(event("delete", 21 * DAY, 0, 121)).unwrap();
    let at_close = meter.quote_from(capped, 11 * DAY).unwrap();
    assert_eq!(at_close.overage_byte_seconds, 60 * u128::from(GB * DAY));
    assert_eq!(at_close.charge_cents, 7);

    subscriptions.bundle = true;
    let bundle = catalog.resolve(&subscriptions).unwrap();
    assert_eq!(bundle.apps, standalone.apps);
    assert_eq!(bundle.included_storage_bytes, 250 * GB);
    assert_eq!(bundle.monthly_cents, 1_200);
}

#[test]
fn meter_rounds_once_after_aggregating_and_zeroes_usage_below_allowance() {
    let catalog = catalog();
    let entitlements = Entitlements {
        included_storage_bytes: GB,
        ..Entitlements::default()
    };
    let terms = catalog.storage_terms(&entitlements, Some(5)).unwrap();
    let month = period(28);
    let mut meter = StorageMeter::new(AccountId::new("synthetic"), month, 0);
    assert_eq!(meter.quote(terms).unwrap().overage_byte_seconds, 0);

    meter.record(event("open", 15 * DAY, 0, 2)).unwrap();
    meter.record(event("same-balance", 22 * DAY, 0, 2)).unwrap();
    assert_eq!(meter.quote(terms).unwrap().charge_cents, 3);
}

#[test]
fn duplicate_events_and_position_conflicts_preserve_usage() {
    let month = period(31);
    let terms = catalog()
        .storage_terms(&Entitlements::default(), Some(10))
        .unwrap();
    let mut meter = StorageMeter::new(AccountId::new("synthetic"), month, 0);
    assert_eq!(meter.record(event("later", DAY, 2, 4)), Ok(true));
    assert_eq!(meter.record(event("earlier", DAY, 1, 3)), Ok(true));
    let usage = meter.quote(terms).unwrap();
    assert_eq!(usage.stored_byte_seconds, 4 * month.gb_month_byte_seconds());

    assert_eq!(meter.record(event("later", DAY, 2, 4)), Ok(false));
    assert_eq!(
        meter.record(event("later", DAY, 2, 9)),
        Err(BillingError::ConflictingEventId)
    );
    assert_eq!(
        meter.record(event("earlier", DAY + 1, 1, 3)),
        Err(BillingError::ConflictingEventId)
    );
    assert_eq!(
        meter.record(event("conflict", DAY, 2, 7)),
        Err(BillingError::ConflictingEventPosition)
    );
    assert_eq!(
        meter.record(event("next-period", month.end(), 0, 5)),
        Err(BillingError::EventOutsidePeriod)
    );
    assert_eq!(meter.quote(terms).unwrap(), usage);
}

#[test]
fn fake_charge_submission_is_idempotent_per_account_and_period() {
    let mut sink = FakeStorageChargeSink::default();
    let month = period(30);
    let terms = catalog()
        .storage_terms(&Entitlements::default(), Some(10))
        .unwrap();
    let meter = StorageMeter::new(AccountId::new("synthetic"), month, GB);
    let cents = meter.quote(terms).unwrap().charge_cents;
    let account = meter.account_id();
    assert_eq!(meter.period(), month);
    let next = BillingPeriod::new(month.end(), month.end() + 31 * DAY).unwrap();
    assert_eq!(block_on(sink.submit(account, month, cents)), Ok(()));
    assert_eq!(block_on(sink.submit(account, month, cents)), Ok(()));
    assert_eq!(
        block_on(sink.submit(account, month, cents + 1)),
        Err(BillingError::ConflictingCharge)
    );
    assert_eq!(
        block_on(sink.submit(&AccountId::new("other-synthetic"), month, cents + 1)),
        Ok(())
    );
    assert_eq!(block_on(sink.submit(account, next, cents + 1)), Ok(()));
    assert_eq!(sink.charges.len(), 3);
}

#[test]
fn invalid_period_and_unrepresentable_amounts_are_rejected() {
    assert_eq!(
        BillingPeriod::new(DAY, DAY),
        Err(BillingError::InvalidPeriod)
    );
    assert_eq!(
        BillingPeriod::new(DAY, 33 * DAY),
        Err(BillingError::InvalidPeriod)
    );
    let mut catalog = catalog();
    assert!(matches!(
        catalog.storage_terms(&Entitlements::default(), Some(u64::MAX)),
        Err(BillingError::Overflow)
    ));

    catalog.payg_microusd_per_gb_month = u64::MAX;
    let terms = catalog
        .storage_terms(&Entitlements::default(), Some(u64::MAX / GB))
        .unwrap();
    let meter = StorageMeter::new(AccountId::new("synthetic"), period(31), u64::MAX);
    assert_eq!(meter.quote(terms), Err(BillingError::Overflow));
}

#[test]
fn metering_after_consent_prorates_the_month_and_ignores_prior_overage() {
    let catalog = catalog();
    let start = 1_767_225_600;
    let duration = 30 * 86_400;
    let period = BillingPeriod::new(start, start + duration).unwrap();
    let consent = start + duration / 2;
    let allowance = 100 * BYTES_PER_GB;
    let entitlements = Entitlements {
        included_storage_bytes: allowance,
        ..Entitlements::default()
    };
    let terms = catalog.storage_terms(&entitlements, Some(4)).unwrap();
    let mut meter = StorageMeter::new(AccountId::new("account"), period, allowance * 2);
    meter
        .record(StorageEvent {
            id: "balance-before-consent".into(),
            at: consent - 1,
            sequence: 0,
            total_bytes: allowance + 8 * BYTES_PER_GB,
        })
        .unwrap();
    let usage = meter.quote_from(terms, consent).unwrap();
    assert_eq!(
        usage.overage_byte_seconds,
        4 * period.gb_month_byte_seconds()
    );
    assert_eq!(usage.charge_cents, 10);
    assert_eq!(
        meter.quote_from(terms, period.end()),
        Err(BillingError::EventOutsidePeriod)
    );
}

#[test]
fn account_id_matches_the_restore_script() {
    let id = AccountId::from_oidc("https://accounts.example.test", &"s".repeat(43));
    assert_eq!(
        id.as_str(),
        "5c3105c89676067a39d18b150a6136a24c6d6cfb1ba0be8e98c1b4efc2ba7497"
    );
}
