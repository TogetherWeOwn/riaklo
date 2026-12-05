use super::*;

fn count(metric: Metric, dimension: &str, count: u64) -> Count {
    Count {
        metric,
        dimension: dimension.into(),
        count,
    }
}

#[test]
fn weeks_start_on_monday_utc() {
    // 2026-12-05 is a Saturday, so its week began on Monday 2026-11-30.
    let saturday = 1796472000;
    assert_eq!(Week::containing(saturday).key(), "2026-11-30");
    let monday = Week::parse("2026-11-30").unwrap();
    assert_eq!(monday.key(), "2026-11-30");
    for offset in [0, 1, 86_399, 6 * 86_400, 7 * 86_400 - 1] {
        assert_eq!(Week::containing(monday.start() + offset), monday);
    }
    assert_eq!(Week::containing(monday.end()).key(), "2026-12-07");
    assert_eq!(Week::containing(monday.start() - 1).key(), "2026-11-23");
    assert_eq!(monday.previous().key(), "2026-11-23");
    assert_eq!(Week::containing(0).key(), "1969-12-29");
}

#[test]
fn week_keys_round_trip_and_reject_non_mondays() {
    let mut week = Week::parse("2024-12-30").unwrap();
    for _ in 0..200 {
        assert_eq!(Week::parse(&week.key()), Some(week));
        week = Week(week.end());
    }
    for key in [
        "2026-12-01",
        "2026-02-30",
        "2026-13-01",
        "2026-1-30",
        "26-11-30",
        "2026/11/30",
        "2026-11-30T00",
        " 2026-11-30",
        "+026-11-30",
        "",
    ] {
        assert_eq!(Week::parse(key), None, "{key}");
    }
    // 2024-02-26 is a Monday inside a leap February.
    assert_eq!(Week::parse("2024-02-26").unwrap().key(), "2024-02-26");
    assert_eq!(
        Week::parse("2024-02-26").unwrap().end(),
        Week::parse("2024-03-04").unwrap().start()
    );
}

#[test]
fn metric_keys_are_unique_and_round_trip() {
    for metric in Metric::ALL {
        assert_eq!(Metric::parse(metric.key()), Some(metric));
    }
    assert_eq!(Metric::parse("email"), None);
    assert_eq!(Metric::parse(""), None);
    let mut keys: Vec<_> = Metric::ALL.iter().map(|metric| metric.key()).collect();
    keys.sort_unstable();
    keys.dedup();
    assert_eq!(keys.len(), Metric::ALL.len());
}

#[test]
fn dimensions_are_closed_per_metric() {
    assert!(Metric::SigninSucceeded.valid_dimension(""));
    assert!(!Metric::SigninSucceeded.valid_dimension("someone@example.test"));
    assert!(Metric::SupportResolved.valid_dimension("le24h"));
    assert!(!Metric::SupportResolved.valid_dimension(""));
    assert!(!Metric::SupportResolved.valid_dimension("le5h"));
    assert!(Metric::ErrorServer.valid_dimension("/account/plan"));
    assert!(Metric::ErrorClient.valid_dimension("/:other"));
    for route in [
        "",
        "account",
        "/Account",
        "/a b",
        "/a?x=1",
        "/with@example.test",
        &format!("/{}", "a".repeat(48)),
    ] {
        assert!(!Metric::ErrorServer.valid_dimension(route), "{route}");
    }
    assert!(Metric::TransferFailed.ingestable());
    assert!(!Metric::SigninSucceeded.ingestable());
    assert!(!Metric::ErrorServer.ingestable());
    assert!(!Metric::UpgradeCompleted.ingestable());
}

#[test]
fn percentages_round_half_up_to_a_tenth() {
    assert_eq!(percent(0, 0), "n/a");
    assert_eq!(percent(0, 7), "0.0%");
    assert_eq!(percent(7, 7), "100.0%");
    assert_eq!(percent(1, 3), "33.3%");
    assert_eq!(percent(2, 3), "66.7%");
    assert_eq!(percent(1, 8), "12.5%");
    assert_eq!(percent(u64::MAX, u64::MAX), "100.0%");
}

#[test]
fn an_empty_week_reads_as_zero_without_dividing() {
    let text = readout("Example", Week::parse("2026-11-30").unwrap(), &[]);
    assert!(text.starts_with("Example weekly record, week of 2026-11-30"));
    assert!(text.contains("Succeeded: 0 of 0 attempts (n/a)"));
    assert!(text.contains("Beta gate (99% of at least 200 attempts): not evaluated, 0 of 200"));
    assert!(text.contains("None recorded"));
    assert!(text.contains("Completed: 0 (n/a of started)"));
}

#[test]
fn the_readout_is_deterministic_and_sums_every_row() {
    let week = Week::parse("2026-11-30").unwrap();
    let rows = vec![
        count(Metric::AccountCreated, "", 40),
        count(Metric::FirstUpload, "", 22),
        count(Metric::SigninSucceeded, "", 180),
        count(Metric::SigninFailed, "", 20),
        count(Metric::TransferSucceeded, "", 199),
        count(Metric::TransferFailed, "", 1),
        count(Metric::ErrorServer, "/signin/confirm", 2),
        count(Metric::ErrorClient, "/signin/confirm", 9),
        count(Metric::ErrorClient, "/account/plan", 1),
        count(Metric::UpgradeStarted, "", 8),
        count(Metric::UpgradeCompleted, "", 3),
        count(Metric::SupportReceived, "", 5),
        count(Metric::SupportResolved, "le4h", 2),
        count(Metric::SupportResolved, "le24h", 1),
        count(Metric::SupportResolved, "gt72h", 1),
        count(Metric::AccountCreated, "", 2),
    ];
    let mut reversed = rows.clone();
    reversed.reverse();
    let text = readout("Example", week, &rows);
    assert_eq!(text, readout("Example", week, &reversed));
    assert_eq!(
        text,
        "Example weekly record, week of 2026-11-30 (Monday to Sunday, UTC)
Aggregate counts only. No member identifiers.

Activation
  Accounts created: 42
  First uploads: 22

Sign-in
  Succeeded: 180 of 200 attempts (90.0%)

Transfers
  Succeeded: 199 of 200 attempts (99.5%)
  Beta gate (99% of at least 200 attempts): met

Errors by route (4xx excludes 404 and 429)
  /account/plan: 4xx 1, 5xx 0
  /signin/confirm: 4xx 9, 5xx 2

Upgrades
  Checkouts started: 8
  Completed: 3 (37.5% of started)

Support
  Reports received: 5
  Resolved: 4
    Resolved within 4 hours: 2
    Resolved 4 to 24 hours: 1
    Resolved 24 to 72 hours: 0
    Resolved after 72 hours: 1
"
    );
}

#[test]
fn the_transfer_gate_needs_the_sample_and_the_rate() {
    let week = Week::parse("2026-11-30").unwrap();
    let gate = |ok, failed| {
        readout(
            "Example",
            week,
            &[
                count(Metric::TransferSucceeded, "", ok),
                count(Metric::TransferFailed, "", failed),
            ],
        )
    };
    assert!(gate(199, 0).contains("not evaluated, 199 of 200"));
    assert!(gate(198, 2).contains("gate (99% of at least 200 attempts): met"));
    assert!(gate(197, 3).contains("gate (99% of at least 200 attempts): not met"));
    assert!(gate(990, 10).contains("attempts): met"));
    assert!(gate(989, 11).contains("attempts): not met"));
}
