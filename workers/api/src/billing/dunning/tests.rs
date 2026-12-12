use serde_json::json;
use suite_core::billing::{Cycle, CycleState};

use super::*;
use crate::billing::Plan;

const T: u64 = 1_800_000_000;
const DAY: u64 = 86_400;

fn row(id: &str, failed_at: Option<u64>) -> EntitlementRow {
    let mut row: EntitlementRow = serde_json::from_value(json!({
        "id": id, "plan": "drive", "monthly_cents": 600, "expires_at": 1,
        "stripe_session": "cs_test_fixture", "stripe_subscription": "sub_fixture",
        "entitlement_revision": 1, "active_plan": "drive", "export_apps": 1
    }))
    .unwrap();
    row.dunning = failed_at.map(|first_failed_at| Dunning {
        cycle: Cycle {
            state: CycleState::Open,
            invoice: "in_fixture".into(),
            invoice_created_at: first_failed_at,
            floor_at: 0,
            first_failed_at,
            last_failed_at: first_failed_at,
            last_event_at: first_failed_at,
            attempts: 1,
            recovered_at: None,
        },
        phase: DunningPolicy::default().phase(first_failed_at, T + 10 * DAY),
    });
    row
}

#[test]
fn dunning_is_on_only_with_the_flag_and_a_plausible_switch_on_time() {
    let at = |clock: u64| clock.to_string();
    assert_eq!(switched_on_at(true, Some(&at(T - DAY)), T), Some(T - DAY));
    assert_eq!(switched_on_at(true, Some(&at(T + 60)), T), Some(T + 60));
    assert_eq!(switched_on_at(false, Some(&at(T - DAY)), T), None);
    assert_eq!(switched_on_at(true, None, T), None);
    for clock in ["", "0", "soon", &at(T + 30 * DAY), &at(T * 1000)] {
        assert_eq!(switched_on_at(true, Some(clock), T), None, "{clock}");
    }
}

#[test]
fn a_past_due_plan_keeps_grace_only_for_a_renewal_and_until_its_cycle_lapses() {
    let open = row("a", Some(T)).dunning.unwrap().cycle;
    for renewal in [true, false] {
        assert_eq!(
            past_due_grace(Some(&open), renewal, T + 10 * DAY),
            Grace::Keep
        );
        assert_eq!(
            past_due_grace(Some(&open), renewal, T + 21 * DAY),
            Grace::Withdraw
        );
    }
    let closed = Cycle {
        state: CycleState::Recovered,
        recovered_at: Some(T + DAY),
        ..open
    };
    for stored in [None, Some(&closed)] {
        assert_eq!(past_due_grace(stored, true, T + 30 * DAY), Grace::OpenCycle);
        assert_eq!(past_due_grace(stored, false, T + 30 * DAY), Grace::Withdraw);
    }
}

#[test]
fn a_clean_account_has_no_dunning_access_or_notice() {
    let rows = [row("a", None)];
    assert_eq!(access(&rows), None);
    assert_eq!(notice_for(&rows, T, "req"), None);
    assert_eq!(rows[0].active_plan, Some(Plan::Drive));
}

#[test]
fn the_strictest_open_cycle_decides_access_and_the_notice() {
    let rows = [row("a", Some(T + 9 * DAY)), row("b", Some(T))];
    assert_eq!(access(&rows), Some(Access::ReadOnly));
    let now = T + 10 * DAY;
    let notice = notice_for(&rows, now, "req-7").unwrap();
    assert_eq!(notice.code, "payment_failed_read_only");
    assert_eq!(notice.request_id, "req-7");
    assert!(notice.exports_kept);
    assert_eq!(notice.first_failed_at, T);
}

#[test]
fn the_notice_serializes_without_account_or_stripe_identifiers() {
    let rows = [row("checkout-secret", Some(T))];
    let text = serde_json::to_string(&notice_for(&rows, T + DAY, "req-1")).unwrap();
    assert!(!text.contains("checkout-secret") && !text.contains("in_fixture"));
    assert!(text.contains(r#""request_id":"req-1""#));
    assert!(text.contains(r#""exports_kept":true"#));
}

fn lapsed() -> EntitlementRow {
    let mut row = row("a", Some(T - 20 * DAY));
    row.active_plan = None;
    row.dunning.as_mut().unwrap().phase = Phase::Lapsed;
    row
}

#[test]
fn a_lapsed_plan_restricts_the_account_only_when_no_other_plan_is_paid() {
    assert_eq!(access(&[lapsed()]), Some(Access::Suspended));
    assert_eq!(access(&[lapsed(), row("b", None)]), None);
    assert_eq!(
        access(&[lapsed(), row("c", Some(T + 9 * DAY))]),
        Some(Access::Full)
    );
}

#[test]
fn a_lapsed_plan_with_another_plan_paid_gives_no_notice_either() {
    assert_eq!(notice_for(&[lapsed(), row("b", None)], T, "req"), None);
    let notice = notice_for(
        &[lapsed(), row("c", Some(T + 9 * DAY))],
        T + 10 * DAY,
        "req",
    );
    assert_eq!(notice.unwrap().code, "payment_failed_retrying");
    let alone = notice_for(&[lapsed()], T + 2 * DAY, "req").unwrap();
    assert_eq!(alone.code, "payment_failed_lapsed");
}
