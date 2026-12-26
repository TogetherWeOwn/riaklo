use serde_json::json;
use suite_core::billing::{App, Cycle, CycleState};

use super::*;
use crate::billing::Plan;

const T: u64 = 1_800_000_000;
const DAY: u64 = 86_400;

fn catalog() -> Catalog {
    let mut catalog = Catalog::from_json(include_str!(
        "../../../../../crates/core/tests/fixtures/billing-test-mode.json"
    ))
    .unwrap();
    catalog.launched_apps.insert(App::Docs);
    catalog
}

fn open_cycle(first_failed_at: u64) -> Cycle {
    Cycle {
        state: CycleState::Open,
        invoice: "in_fixture".into(),
        invoice_created_at: first_failed_at,
        floor_at: 0,
        first_failed_at,
        last_failed_at: first_failed_at,
        last_event_at: first_failed_at,
        attempts: 1,
        recovered_at: None,
    }
}

fn plan_row(id: &str, plan: Plan, active: bool) -> EntitlementRow {
    serde_json::from_value(json!({
        "id": id, "plan": plan, "monthly_cents": 600, "expires_at": 1,
        "stripe_session": "cs_test_fixture", "stripe_subscription": "sub_fixture",
        "entitlement_revision": 1, "active_plan": active.then_some(plan), "export_apps": 1
    }))
    .unwrap()
}

fn evaluated(
    mut rows: Vec<EntitlementRow>,
    cycles: Vec<(&str, Cycle)>,
    now: u64,
) -> Vec<EntitlementRow> {
    attach(
        &mut rows,
        cycles
            .into_iter()
            .map(|(checkout, cycle)| (checkout.to_owned(), cycle)),
        now,
    );
    rows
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
    let open = open_cycle(T);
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
    let catalog = catalog();
    let account = AccountId::new("acct");
    let rows = evaluated(vec![plan_row("a", Plan::Drive, true)], vec![], T);
    let view = View::from_rows(&account, &catalog, &rows, "req").unwrap();
    assert_eq!(view.access(), None);
    assert_eq!(view.dunning(), None);
    assert_eq!(rows[0].active_plan, Some(Plan::Drive));
}

#[test]
fn attach_ignores_recovered_cycles_and_clears_lapsed_active_plans() {
    let mut recovered = open_cycle(T - 30 * DAY);
    recovered.state = CycleState::Recovered;
    recovered.recovered_at = Some(T - 29 * DAY);
    let rows = evaluated(
        vec![
            plan_row("a", Plan::Drive, true),
            plan_row("b", Plan::Docs, true),
        ],
        vec![("a", recovered), ("b", open_cycle(T - 21 * DAY))],
        T,
    );
    assert!(rows[0].dunning.is_none());
    assert_eq!(rows[0].active_plan, Some(Plan::Drive));
    assert_eq!(rows[1].dunning.as_ref().unwrap().phase(), Phase::Lapsed);
    assert_eq!(rows[1].active_plan, None);
}

#[test]
fn the_strictest_open_cycle_decides_access_and_the_notice() {
    let catalog = catalog();
    let account = AccountId::new("acct");
    let now = T + 10 * DAY;
    let rows = evaluated(
        vec![
            plan_row("a", Plan::Drive, true),
            plan_row("b", Plan::Docs, true),
        ],
        vec![("a", open_cycle(T + 9 * DAY)), ("b", open_cycle(T))],
        now,
    );
    let view = View::from_rows(&account, &catalog, &rows, "req-7").unwrap();
    assert_eq!(view.access(), Some(Access::ReadOnly));
    let notice = view.dunning().unwrap();
    assert_eq!(notice.code, "payment_failed_read_only");
    assert_eq!(notice.access, Access::ReadOnly);
    assert_eq!(notice.request_id, "req-7");
    assert!(notice.exports_kept);
    assert_eq!(notice.first_failed_at, T);
}

#[test]
fn the_notice_serializes_without_account_or_stripe_identifiers() {
    let catalog = catalog();
    let account = AccountId::new("acct");
    let rows = evaluated(
        vec![plan_row("checkout-secret", Plan::Drive, true)],
        vec![("checkout-secret", open_cycle(T))],
        T + DAY,
    );
    let view = View::from_rows(&account, &catalog, &rows, "req-1").unwrap();
    let text = serde_json::to_string(&view).unwrap();
    assert!(!text.contains("checkout-secret") && !text.contains("in_fixture"));
    assert!(text.contains(r#""access":"full""#));
    assert!(text.contains(r#""request_id":"req-1""#));
    assert!(text.contains(r#""exports_kept":true"#));
}

#[test]
fn notice_and_access_always_agree_across_all_two_plan_combinations_and_boundaries() {
    let catalog = catalog();
    let account = AccountId::new("acct");
    let now = T + 30 * DAY;
    let offsets = [
        None,
        Some(0),
        Some(7 * DAY - 1),
        Some(7 * DAY),
        Some(21 * DAY - 1),
        Some(21 * DAY),
        Some(25 * DAY),
    ];

    for first_age in offsets {
        for second_age in offsets {
            let mut rows = vec![
                plan_row("a", Plan::Drive, true),
                plan_row("b", Plan::Docs, true),
            ];
            let mut cycles = Vec::new();
            if let Some(age) = first_age {
                cycles.push(("a", open_cycle(now - age)));
            }
            if let Some(age) = second_age {
                cycles.push(("b", open_cycle(now - age)));
            }
            rows = evaluated(rows, cycles, now);
            let view = View::from_rows(&account, &catalog, &rows, "req-matrix").unwrap();
            assert_eq!(
                view.access(),
                view.dunning().map(|notice| notice.access),
                "first={first_age:?}, second={second_age:?}"
            );
            let serialized = serde_json::to_value(&view).unwrap();
            assert_eq!(
                serialized.get("access").is_some(),
                serialized.get("dunning").is_some(),
                "wire keys must appear together: {serialized}"
            );
            if let Some(dunning_json) = serialized.get("dunning") {
                assert_eq!(serialized.get("access"), dunning_json.get("access"));
            }
            if !view.active_plans.is_empty() {
                assert_ne!(
                    view.access(),
                    Some(Access::Suspended),
                    "a second paid plan must suppress suspended access and notice"
                );
            }
        }
    }
}

#[test]
fn a_lapsed_plan_restricts_only_when_no_launched_plan_remains_paid() {
    let catalog = catalog();
    let account = AccountId::new("acct");
    let now = T + 30 * DAY;

    let alone_rows = evaluated(
        vec![plan_row("a", Plan::Drive, true)],
        vec![("a", open_cycle(now - 21 * DAY))],
        now,
    );
    let alone = View::from_rows(&account, &catalog, &alone_rows, "req").unwrap();
    assert_eq!(alone.access(), Some(Access::Suspended));
    assert_eq!(alone.dunning().unwrap().code, "payment_failed_lapsed");

    let paid_other_rows = evaluated(
        vec![
            plan_row("a", Plan::Drive, true),
            plan_row("b", Plan::Docs, true),
        ],
        vec![("a", open_cycle(now - 21 * DAY))],
        now,
    );
    let paid_other = View::from_rows(&account, &catalog, &paid_other_rows, "req").unwrap();
    assert_eq!(paid_other.access(), None);
    assert_eq!(paid_other.dunning(), None);

    let retrying_other_rows = evaluated(
        vec![
            plan_row("a", Plan::Drive, true),
            plan_row("b", Plan::Docs, true),
        ],
        vec![
            ("a", open_cycle(now - 21 * DAY)),
            ("b", open_cycle(now - DAY)),
        ],
        now,
    );
    let retrying_other = View::from_rows(&account, &catalog, &retrying_other_rows, "req").unwrap();
    assert_eq!(retrying_other.access(), Some(Access::Full));
    assert_eq!(
        retrying_other.dunning().unwrap().code,
        "payment_failed_retrying"
    );

    let unlaunched_other_rows = evaluated(
        vec![
            plan_row("a", Plan::Drive, true),
            plan_row("mail", Plan::Mail, true),
        ],
        vec![("a", open_cycle(now - 21 * DAY))],
        now,
    );
    let unlaunched_other =
        View::from_rows(&account, &catalog, &unlaunched_other_rows, "req").unwrap();
    assert!(unlaunched_other.active_plans.is_empty());
    assert_eq!(unlaunched_other.access(), Some(Access::Suspended));
    assert_eq!(
        unlaunched_other.dunning().unwrap().code,
        "payment_failed_lapsed"
    );

    let boundary_rows = evaluated(
        vec![
            plan_row("a", Plan::Drive, true),
            plan_row("b", Plan::Docs, true),
        ],
        vec![("a", open_cycle(T))],
        T + 21 * DAY - 1,
    );
    let boundary = View::from_rows(&account, &catalog, &boundary_rows, "req").unwrap();
    assert_eq!(boundary.access(), Some(Access::ReadOnly));
    assert_eq!(boundary.dunning().unwrap().code, "payment_failed_read_only");
    assert_eq!(boundary.dunning().unwrap().access, Access::ReadOnly);
}

#[test]
fn unrelated_and_replayed_payments_keep_lapsed_account_suspended_including_withdrawn_plan() {
    let catalog = catalog();
    let account = AccountId::new("acct");

    let Transition::Apply(z_paid) = Cycle::paid(None, "in_z", T + DAY) else {
        panic!("Z paid");
    };
    let Transition::Apply(a_failed) = Cycle::failed(
        Some(&z_paid),
        "in_a",
        T + 30 * DAY + 100,
        T + 30 * DAY + 100,
        1,
    ) else {
        panic!("A failed");
    };
    let Transition::Apply(b_failed) =
        Cycle::failed(Some(&a_failed), "in_b", T + 60 * DAY, T + 60 * DAY + 100, 1)
    else {
        panic!("B failed");
    };
    let after_replay = match Cycle::paid(Some(&b_failed), "in_z", T + DAY) {
        Transition::Apply(cycle) => cycle,
        Transition::Ignore => b_failed,
    };
    let now = T + 60 * DAY + 100;
    assert_eq!(
        past_due_grace(Some(&after_replay), true, now),
        Grace::Withdraw
    );
    let rows = evaluated(
        vec![plan_row("a", Plan::Drive, true)],
        vec![("a", after_replay)],
        now,
    );
    let view = View::from_rows(&account, &catalog, &rows, "req-f1").unwrap();
    assert_eq!(view.access(), Some(Access::Suspended));
    assert_eq!(view.dunning().unwrap().code, "payment_failed_lapsed");
    assert!(view.active_plans.is_empty());
    assert!(view.apps.is_empty());

    let Transition::Apply(z2) = Cycle::failed(None, "in_z", T, T, 1) else {
        panic!("Z fails");
    };
    let Transition::Apply(a2) = Cycle::failed(Some(&z2), "in_a", T + 30 * DAY, T + 30 * DAY, 1)
    else {
        panic!("A fails");
    };
    let Transition::Apply(b2) = Cycle::failed(Some(&a2), "in_b", T + 60 * DAY, T + 60 * DAY, 1)
    else {
        panic!("B fails");
    };
    let after_late_z = match Cycle::paid(Some(&b2), "in_z", T + 60 * DAY - 3600) {
        Transition::Apply(cycle) => cycle,
        Transition::Ignore => b2,
    };
    let now2 = T + 60 * DAY;
    assert_eq!(
        past_due_grace(Some(&after_late_z), true, now2),
        Grace::Withdraw
    );
    for active_in_db in [true, false] {
        let rows = evaluated(
            vec![plan_row("a", Plan::Drive, active_in_db)],
            vec![("a", after_late_z.clone())],
            now2,
        );
        let view = View::from_rows(&account, &catalog, &rows, "req-f2").unwrap();
        assert_eq!(
            view.access(),
            Some(Access::Suspended),
            "active_in_db={active_in_db}"
        );
        assert_eq!(view.dunning().unwrap().code, "payment_failed_lapsed");
        assert!(view.active_plans.is_empty());
        assert!(view.apps.is_empty());
    }
}
