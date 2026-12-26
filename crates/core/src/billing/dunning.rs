use serde::{Deserialize, Serialize};

const DAY: u64 = 86_400;

/// The invoice of a cycle opened from the subscription's past-due status alone.
pub const UNKNOWN: &str = "unknown";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DunningPolicy {
    /// Expected payment retries, in days after the first failure.
    pub retry_days: [u64; 4],
    /// Full access continues until this many days after the first failure.
    pub grace_days: u64,
    /// Read-only access continues for this many further days.
    pub read_only_days: u64,
}

impl Default for DunningPolicy {
    fn default() -> Self {
        Self {
            retry_days: [1, 3, 5, 7],
            grace_days: 7,
            read_only_days: 14,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Phase {
    Retrying,
    ReadOnly,
    Lapsed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Access {
    Full,
    ReadOnly,
    Suspended,
}

impl Phase {
    pub fn access(self) -> Access {
        match self {
            Self::Retrying => Access::Full,
            Self::ReadOnly => Access::ReadOnly,
            Self::Lapsed => Access::Suspended,
        }
    }
}

impl DunningPolicy {
    fn grace_end(&self, first_failed_at: u64) -> u64 {
        first_failed_at.saturating_add(self.grace_days.saturating_mul(DAY))
    }

    fn lapse_at(&self, first_failed_at: u64) -> u64 {
        self.grace_end(first_failed_at)
            .saturating_add(self.read_only_days.saturating_mul(DAY))
    }

    pub fn phase(&self, first_failed_at: u64, now: u64) -> Phase {
        if now < self.grace_end(first_failed_at) {
            Phase::Retrying
        } else if now < self.lapse_at(first_failed_at) {
            Phase::ReadOnly
        } else {
            Phase::Lapsed
        }
    }

    /// The next scheduled retry strictly after `now`, if any remain.
    pub fn next_retry_at(&self, first_failed_at: u64, now: u64) -> Option<u64> {
        self.retry_days
            .iter()
            .map(|days| first_failed_at.saturating_add(days.saturating_mul(DAY)))
            .find(|&at| at > now)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CycleState {
    Open,
    Recovered,
}

/// One failed-renewal cycle for a subscription.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Cycle {
    pub state: CycleState,
    pub invoice: String,
    /// When Stripe created `invoice`. The cycle follows the invoice created last.
    pub invoice_created_at: u64,
    /// A cycle opened from the subscription's status alone ignores failures created
    /// at or before this time: the clock of the closed cycle it replaced, which already
    /// accounts for every payment up to then.
    pub floor_at: u64,
    pub first_failed_at: u64,
    pub last_failed_at: u64,
    pub last_event_at: u64,
    pub attempts: u32,
    pub recovered_at: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Transition {
    Apply(Cycle),
    Ignore,
}

enum Slot<'a> {
    Empty,
    Closed(&'a Cycle),
    StatusOnly(&'a Cycle),
    Tracked(&'a Cycle),
}

impl<'a> Slot<'a> {
    fn of(previous: Option<&'a Cycle>) -> Self {
        match previous {
            None => Self::Empty,
            Some(cycle) if cycle.state == CycleState::Recovered => Self::Closed(cycle),
            Some(cycle) if cycle.invoice == UNKNOWN => Self::StatusOnly(cycle),
            Some(cycle) => Self::Tracked(cycle),
        }
    }
}

impl Cycle {
    /// `invoice.payment_failed`. `created` is the Stripe event time and `invoice_created`
    /// the invoice's own creation time. Events at or before a settled cycle or status-only
    /// floor cannot open or enter a cycle, and a later cycle begins strictly after recovery.
    /// The cycle follows the invoice created last, so neither paying an older invoice nor a
    /// failing retry of one switches it.
    pub fn failed(
        previous: Option<&Self>,
        invoice: &str,
        invoice_created: u64,
        created: u64,
        attempts: u32,
    ) -> Transition {
        if created == 0 || invoice == UNKNOWN {
            return Transition::Ignore;
        }
        match Slot::of(previous) {
            Slot::Empty => Transition::Apply(Self {
                state: CycleState::Open,
                invoice: invoice.to_owned(),
                invoice_created_at: invoice_created,
                floor_at: 0,
                first_failed_at: created,
                last_failed_at: created,
                last_event_at: created,
                attempts,
                recovered_at: None,
            }),
            Slot::Closed(cycle) if created <= cycle.last_event_at => Transition::Ignore,
            Slot::Closed(cycle) => Transition::Apply(Self {
                state: CycleState::Open,
                invoice: invoice.to_owned(),
                invoice_created_at: invoice_created,
                floor_at: cycle.last_event_at,
                first_failed_at: created,
                last_failed_at: created,
                last_event_at: created,
                attempts,
                recovered_at: None,
            }),
            Slot::StatusOnly(cycle) if created <= cycle.floor_at => Transition::Ignore,
            Slot::StatusOnly(cycle) => Transition::Apply(Self {
                invoice: invoice.to_owned(),
                invoice_created_at: invoice_created,
                first_failed_at: created.min(cycle.first_failed_at),
                last_failed_at: created.max(cycle.last_failed_at),
                last_event_at: created.max(cycle.last_event_at),
                attempts: attempts.max(cycle.attempts),
                ..cycle.clone()
            }),
            Slot::Tracked(cycle) if created < cycle.last_event_at => Transition::Ignore,
            Slot::Tracked(cycle) => {
                let newest =
                    invoice == cycle.invoice || invoice_created >= cycle.invoice_created_at;
                Transition::Apply(Self {
                    invoice: if newest { invoice } else { &cycle.invoice }.to_owned(),
                    invoice_created_at: if newest {
                        invoice_created
                    } else {
                        cycle.invoice_created_at
                    },
                    last_failed_at: created.max(cycle.last_failed_at),
                    last_event_at: created,
                    attempts: if newest {
                        attempts.max(cycle.attempts)
                    } else {
                        cycle.attempts
                    },
                    ..cycle.clone()
                })
            }
        }
    }

    /// A subscription is past due with no open cycle (its failure event is late or was
    /// missed): open one from `now`, so full access always has a deadline. It starts no
    /// earlier than the closed cycle's clock, or `not_before` (when dunning was switched
    /// on), and remembers that clock as its floor.
    pub fn status_only(previous: Option<&Self>, now: u64, not_before: u64) -> Transition {
        let floor_at = previous
            .map_or(0, |cycle| cycle.last_event_at)
            .max(not_before);
        match Slot::of(previous) {
            Slot::StatusOnly(_) | Slot::Tracked(_) => Transition::Ignore,
            Slot::Empty | Slot::Closed(_) => {
                let opened = now.max(floor_at).max(1);
                Transition::Apply(Self {
                    state: CycleState::Open,
                    invoice: UNKNOWN.to_owned(),
                    invoice_created_at: 0,
                    floor_at,
                    first_failed_at: opened,
                    last_failed_at: opened,
                    last_event_at: opened,
                    attempts: 1,
                    recovered_at: None,
                })
            }
        }
    }

    /// `invoice.paid`. Only payment of the invoice that opened the cycle ends it. With no
    /// cycle yet, payment is stored as a closed cycle so a failure created at or before it
    /// cannot open one.
    pub fn paid(previous: Option<&Self>, invoice: &str, created: u64) -> Transition {
        if created == 0 {
            return Transition::Ignore;
        }
        match Slot::of(previous) {
            Slot::Empty => Transition::Apply(Self {
                state: CycleState::Recovered,
                invoice: invoice.to_owned(),
                invoice_created_at: created,
                floor_at: 0,
                first_failed_at: created,
                last_failed_at: created,
                last_event_at: created,
                attempts: 0,
                recovered_at: Some(created),
            }),
            Slot::Closed(cycle) if created > cycle.last_event_at => Transition::Apply(Self {
                last_event_at: created,
                ..cycle.clone()
            }),
            Slot::Closed(_) | Slot::StatusOnly(_) => Transition::Ignore,
            Slot::Tracked(cycle)
                if cycle.invoice == invoice
                    && created >= cycle.first_failed_at
                    && created >= cycle.invoice_created_at
                    && created > cycle.floor_at =>
            {
                Transition::Apply(Self {
                    state: CycleState::Recovered,
                    last_event_at: created.max(cycle.last_event_at),
                    recovered_at: Some(created),
                    ..cycle.clone()
                })
            }
            Slot::Tracked(_) => Transition::Ignore,
        }
    }

    /// The subscription ended or is active again: close any open cycle as of `now`.
    pub fn closed(previous: Option<&Self>, now: u64) -> Transition {
        let at = now.max(1);
        match Slot::of(previous) {
            Slot::Closed(_) => Transition::Ignore,
            Slot::StatusOnly(cycle) | Slot::Tracked(cycle) => Transition::Apply(Self {
                state: CycleState::Recovered,
                last_event_at: at.max(cycle.last_event_at),
                recovered_at: Some(at),
                ..cycle.clone()
            }),
            Slot::Empty => Transition::Apply(Self {
                state: CycleState::Recovered,
                invoice: "none".to_owned(),
                invoice_created_at: 0,
                floor_at: 0,
                first_failed_at: at,
                last_failed_at: at,
                last_event_at: at,
                attempts: 0,
                recovered_at: Some(at),
            }),
        }
    }

    /// Close an open cycle whose last recorded event predates `enabled_at`.
    pub fn close_before(self, enabled_at: u64) -> Self {
        if self.state == CycleState::Open && self.last_event_at < enabled_at {
            Self {
                state: CycleState::Recovered,
                last_event_at: enabled_at,
                recovered_at: Some(enabled_at),
                ..self
            }
        } else {
            self
        }
    }

    pub fn phase(&self, policy: &DunningPolicy, now: u64) -> Option<Phase> {
        (self.state == CycleState::Open).then(|| policy.phase(self.first_failed_at, now))
    }
}

/// The member-facing summary. `request_id` is the request that produced it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Notice {
    pub code: &'static str,
    pub phase: Phase,
    pub access: Access,
    pub exports_kept: bool,
    pub first_failed_at: u64,
    pub next_retry_at: Option<u64>,
    pub read_only_at: u64,
    pub lapses_at: u64,
    pub request_id: String,
}

impl DunningPolicy {
    pub fn notice_for_open(&self, first_failed_at: u64, now: u64, request_id: &str) -> Notice {
        let phase = self.phase(first_failed_at, now);
        Notice {
            code: match phase {
                Phase::Retrying => "payment_failed_retrying",
                Phase::ReadOnly => "payment_failed_read_only",
                Phase::Lapsed => "payment_failed_lapsed",
            },
            phase,
            access: phase.access(),
            exports_kept: true,
            first_failed_at,
            next_retry_at: (phase == Phase::Retrying)
                .then(|| self.next_retry_at(first_failed_at, now))
                .flatten(),
            read_only_at: self.grace_end(first_failed_at),
            lapses_at: self.lapse_at(first_failed_at),
            request_id: request_id.to_owned(),
        }
    }

    pub fn notice(&self, cycle: &Cycle, now: u64, request_id: &str) -> Option<Notice> {
        (cycle.state == CycleState::Open)
            .then(|| self.notice_for_open(cycle.first_failed_at, now, request_id))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const T: u64 = 1_800_000_000;

    fn open() -> Cycle {
        let Transition::Apply(cycle) = Cycle::failed(None, "in_a", T, T, 1) else {
            panic!("a first failure opens a cycle");
        };
        cycle
    }

    #[test]
    fn access_follows_the_grace_and_read_only_windows() {
        let policy = DunningPolicy::default();
        assert_eq!(policy.phase(T, T).access(), Access::Full);
        assert_eq!(policy.phase(T, T + 7 * DAY - 1).access(), Access::Full);
        assert_eq!(policy.phase(T, T + 7 * DAY).access(), Access::ReadOnly);
        assert_eq!(policy.phase(T, T + 21 * DAY - 1).access(), Access::ReadOnly);
        assert_eq!(policy.phase(T, T + 21 * DAY).access(), Access::Suspended);
    }

    #[test]
    fn retries_follow_the_schedule_and_end_with_grace() {
        let policy = DunningPolicy::default();
        assert_eq!(policy.next_retry_at(T, T), Some(T + DAY));
        assert_eq!(policy.next_retry_at(T, T + DAY), Some(T + 3 * DAY));
        assert_eq!(policy.next_retry_at(T, T + 6 * DAY), Some(T + 7 * DAY));
        assert_eq!(policy.next_retry_at(T, T + 7 * DAY), None);
    }

    #[test]
    fn a_failed_payment_keeps_the_first_failure_time_and_the_highest_attempt() {
        let first = open();
        let Transition::Apply(second) =
            Cycle::failed(Some(&first), "in_a", T + 3 * DAY, T + 3 * DAY, 2)
        else {
            panic!("a later failure updates the cycle");
        };
        assert_eq!(second.first_failed_at, T);
        assert_eq!(second.last_failed_at, T + 3 * DAY);
        assert_eq!(second.attempts, 2);
        let Transition::Apply(third) =
            Cycle::failed(Some(&second), "in_a", T + 3 * DAY, T + 3 * DAY, 1)
        else {
            panic!("a same-second redelivery still applies");
        };
        assert_eq!(third, second);
    }

    #[test]
    fn stale_events_never_reopen_or_change_a_cycle() {
        let first = open();
        let Transition::Apply(paid) = Cycle::paid(Some(&first), "in_a", T + DAY) else {
            panic!("payment recovers the cycle");
        };
        assert_eq!(paid.state, CycleState::Recovered);
        assert_eq!(paid.recovered_at, Some(T + DAY));
        assert_eq!(
            Cycle::failed(Some(&paid), "in_a", T + 100, T + 100, 2),
            Transition::Ignore
        );
        assert_eq!(paid.phase(&DunningPolicy::default(), T + 30 * DAY), None);
    }

    #[test]
    fn a_new_failure_after_recovery_starts_a_fresh_cycle() {
        let first = open();
        let Transition::Apply(paid) = Cycle::paid(Some(&first), "in_a", T + DAY) else {
            panic!("payment recovers the cycle");
        };
        let Transition::Apply(next) =
            Cycle::failed(Some(&paid), "in_b", T + 31 * DAY, T + 31 * DAY, 1)
        else {
            panic!("a later failure opens a new cycle");
        };
        assert_eq!(next.state, CycleState::Open);
        assert_eq!(next.invoice, "in_b");
        assert_eq!(next.first_failed_at, T + 31 * DAY);
        assert_eq!(next.recovered_at, None);
    }

    #[test]
    fn only_the_opening_invoice_recovers_a_cycle() {
        let first = open();
        assert_eq!(
            Cycle::paid(Some(&first), "in_other", T + 1),
            Transition::Ignore
        );
        let Transition::Apply(paid) = Cycle::paid(Some(&first), "in_a", T + 1) else {
            panic!("payment recovers the cycle");
        };
        assert_eq!(Cycle::paid(Some(&paid), "in_a", T), Transition::Ignore);
        assert_eq!(Cycle::paid(Some(&first), "in_a", T - 1), Transition::Ignore);
    }

    #[test]
    fn the_notice_carries_the_request_id_and_always_keeps_exports() {
        let policy = DunningPolicy::default();
        let cycle = open();
        let retrying = policy.notice(&cycle, T + DAY, "req-1").unwrap();
        assert_eq!(retrying.code, "payment_failed_retrying");
        assert_eq!(retrying.access, Access::Full);
        assert_eq!(retrying.next_retry_at, Some(T + 3 * DAY));
        assert_eq!(retrying.read_only_at, T + 7 * DAY);
        assert_eq!(retrying.request_id, "req-1");
        let read_only = policy.notice(&cycle, T + 8 * DAY, "req-2").unwrap();
        assert_eq!(read_only.access, Access::ReadOnly);
        assert_eq!(read_only.next_retry_at, None);
        let lapsed = policy.notice(&cycle, T + 22 * DAY, "req-3").unwrap();
        assert_eq!(lapsed.access, Access::Suspended);
        assert!([&retrying, &read_only, &lapsed]
            .iter()
            .all(|notice| notice.exports_kept));
    }

    #[test]
    fn a_payment_before_any_failure_blocks_a_late_failure() {
        let Transition::Apply(paid) = Cycle::paid(None, "in_a", T + DAY) else {
            panic!("payment is stored as a closed cycle");
        };
        assert_eq!(paid.state, CycleState::Recovered);
        assert_eq!(
            Cycle::failed(Some(&paid), "in_a", T, T, 1),
            Transition::Ignore
        );
        assert!(matches!(
            Cycle::failed(Some(&paid), "in_b", T + 2 * DAY, T + 2 * DAY, 1),
            Transition::Apply(next) if next.state == CycleState::Open
        ));
    }

    #[test]
    fn a_payment_after_a_closed_cycle_blocks_a_late_failure() {
        let Transition::Apply(closed) = Cycle::closed(None, T) else {
            panic!("closes");
        };
        let Transition::Apply(paid) = Cycle::paid(Some(&closed), "in_a", T + 2 * DAY) else {
            panic!("a payment advances a closed cycle");
        };
        assert_eq!(paid.state, CycleState::Recovered);
        assert_eq!(
            Cycle::failed(Some(&paid), "in_a", T + DAY, T + DAY, 1),
            Transition::Ignore
        );
        assert_eq!(
            Cycle::paid(Some(&paid), "in_a", T + DAY),
            Transition::Ignore
        );
    }

    #[test]
    fn paying_an_older_invoice_does_not_end_a_newer_failure() {
        let first = open();
        let Transition::Apply(both) =
            Cycle::failed(Some(&first), "in_b", T + 30 * DAY, T + 30 * DAY, 1)
        else {
            panic!("a later invoice failure joins the cycle");
        };
        assert_eq!(both.invoice, "in_b");
        assert_eq!(both.first_failed_at, T);
        assert_eq!(
            Cycle::paid(Some(&both), "in_a", T + 31 * DAY),
            Transition::Ignore
        );
        assert!(matches!(
            Cycle::paid(Some(&both), "in_b", T + 31 * DAY),
            Transition::Apply(cycle) if cycle.state == CycleState::Recovered
        ));
    }

    #[test]
    fn a_status_only_cycle_takes_the_real_invoice_in_any_order() {
        let Transition::Apply(unknown) = Cycle::status_only(None, T + 100, 0) else {
            panic!("opens");
        };
        assert_eq!(unknown.invoice, UNKNOWN);
        let Transition::Apply(real) = Cycle::failed(Some(&unknown), "in_a", T, T, 1) else {
            panic!("the real failure fills in the invoice");
        };
        assert_eq!(real.invoice, "in_a");
        assert_eq!(real.first_failed_at, T);
        assert!(matches!(
            Cycle::paid(Some(&real), "in_a", T + 200),
            Transition::Apply(cycle) if cycle.state == CycleState::Recovered
        ));
    }

    #[test]
    fn a_status_only_cycle_ignores_a_stale_failure_of_a_paid_invoice() {
        let Transition::Apply(paid) = Cycle::paid(Some(&open()), "in_a", T + DAY) else {
            panic!("payment recovers the cycle");
        };
        let Transition::Apply(status) = Cycle::status_only(Some(&paid), T + 40 * DAY, 0) else {
            panic!("opens");
        };
        assert_eq!(status.floor_at, T + DAY);
        assert_eq!(
            Cycle::failed(Some(&status), "in_a", T, T + 100, 1),
            Transition::Ignore
        );
        let Transition::Apply(real) =
            Cycle::failed(Some(&status), "in_b", T + 39 * DAY, T + 39 * DAY, 1)
        else {
            panic!("a newer failure fills in the invoice");
        };
        assert_eq!(real.invoice, "in_b");
        assert_eq!(real.first_failed_at, T + 39 * DAY);
        assert_eq!(real.floor_at, T + DAY);
    }

    #[test]
    fn a_status_only_cycle_never_starts_before_dunning_was_switched_on() {
        let Transition::Apply(status) = Cycle::status_only(None, T, T + 5 * DAY) else {
            panic!("a past-due subscription opens a cycle");
        };
        assert_eq!(status.first_failed_at, T + 5 * DAY);
        assert_eq!(status.floor_at, T + 5 * DAY);
        assert_eq!(
            Cycle::failed(Some(&status), "in_old", T, T + DAY, 1),
            Transition::Ignore
        );
    }

    #[test]
    fn a_status_only_cycle_never_starts_before_the_closed_clock() {
        let Transition::Apply(closed) = Cycle::closed(None, T + 10 * DAY) else {
            panic!("closes");
        };
        let Transition::Apply(status) = Cycle::status_only(Some(&closed), T, 0) else {
            panic!("opens");
        };
        assert_eq!(status.first_failed_at, T + 10 * DAY);
        assert_eq!(
            Cycle::status_only(Some(&status), T + 20 * DAY, 0),
            Transition::Ignore
        );
    }

    #[test]
    fn a_failing_retry_of_an_older_invoice_does_not_switch_the_cycle() {
        let first = open();
        let Transition::Apply(both) =
            Cycle::failed(Some(&first), "in_b", T + 30 * DAY - 50, T + 30 * DAY, 1)
        else {
            panic!("a newer invoice failure joins the cycle");
        };
        assert_eq!((both.invoice.as_str(), both.attempts), ("in_b", 1));
        let Transition::Apply(retry) = Cycle::failed(Some(&both), "in_a", T, T + 30 * DAY + DAY, 3)
        else {
            panic!("the retry is a failure that still counts as an event");
        };
        assert_eq!(retry.invoice, "in_b");
        assert_eq!(retry.invoice_created_at, T + 30 * DAY - 50);
        assert_eq!(retry.attempts, 1);
        assert_eq!(retry.last_event_at, T + 30 * DAY + DAY);
        assert_eq!(retry.first_failed_at, T);
        assert_eq!(
            Cycle::paid(Some(&retry), "in_a", T + 32 * DAY),
            Transition::Ignore
        );
    }

    #[test]
    fn an_ended_subscription_closes_its_cycle() {
        let first = open();
        let Transition::Apply(closed) = Cycle::closed(Some(&first), T + 7 * DAY) else {
            panic!("an open cycle closes");
        };
        assert_eq!(closed.state, CycleState::Recovered);
        assert_eq!(closed.phase(&DunningPolicy::default(), T + 30 * DAY), None);
        assert_eq!(
            Cycle::closed(Some(&closed), T + 8 * DAY),
            Transition::Ignore
        );
        assert!(matches!(Cycle::closed(None, T), Transition::Apply(_)));
    }

    #[test]
    fn same_second_stale_failure_never_reopens_or_crosses_floor() {
        let Transition::Apply(paid) = Cycle::paid(Some(&open()), "in_a", T + DAY) else {
            panic!("payment recovers the cycle");
        };
        assert_eq!(
            Cycle::failed(Some(&paid), "in_a", T, T + DAY, 2),
            Transition::Ignore
        );
        let Transition::Apply(status) = Cycle::status_only(Some(&paid), T + 40 * DAY, 0) else {
            panic!("opens status-only cycle");
        };
        assert_eq!(status.floor_at, T + DAY);
        assert_eq!(
            Cycle::failed(Some(&status), "in_a", T, T + DAY, 2),
            Transition::Ignore
        );
        assert_eq!(
            Cycle::failed(Some(&status), UNKNOWN, T + 39 * DAY, T + 39 * DAY, 1),
            Transition::Ignore
        );
    }

    #[test]
    fn exhaustive_model_check_three_invoices_around_floor_at() {
        use std::collections::{BTreeSet, VecDeque};

        #[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
        struct CycleKey {
            open: bool,
            invoice: String,
            invoice_created_at: u64,
            floor_at: u64,
            first_failed_at: u64,
            last_failed_at: u64,
            last_event_at: u64,
            attempts: u32,
            recovered_at: Option<u64>,
        }

        #[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
        struct Snapshot {
            cycle: Option<CycleKey>,
            receipts: u16,
            z_settled: bool,
            open_deadline: u64,
            a_recorded: bool,
            status_opened: bool,
        }

        fn key(cycle: &Option<Cycle>) -> Option<CycleKey> {
            cycle.as_ref().map(|c| CycleKey {
                open: c.state == CycleState::Open,
                invoice: c.invoice.clone(),
                invoice_created_at: c.invoice_created_at,
                floor_at: c.floor_at,
                first_failed_at: c.first_failed_at,
                last_failed_at: c.last_failed_at,
                last_event_at: c.last_event_at,
                attempts: c.attempts,
                recovered_at: c.recovered_at,
            })
        }

        fn track_open(
            previous: &Option<Cycle>,
            next: &Option<Cycle>,
            open_deadline: u64,
            a_recorded: bool,
        ) -> (u64, bool) {
            let Some(curr) = next.as_ref().filter(|c| c.state == CycleState::Open) else {
                return (0, false);
            };
            let was_open = previous
                .as_ref()
                .is_some_and(|c| c.state == CycleState::Open);
            let next_deadline = if was_open {
                open_deadline.min(curr.first_failed_at)
            } else {
                curr.first_failed_at
            };
            let next_a = a_recorded || (curr.invoice == "in_a" && curr.first_failed_at <= 4);
            (next_deadline, next_a)
        }

        fn check_invariants(
            previous: &Option<Cycle>,
            next: &Option<Cycle>,
            z_settled: bool,
            open_deadline: u64,
            a_recorded: bool,
            status_opened: bool,
        ) {
            if let (Some(prev), Some(curr)) = (previous, next) {
                if prev.state == CycleState::Open && curr.state == CycleState::Open {
                    assert!(
                        curr.first_failed_at <= prev.first_failed_at,
                        "open cycle must never advance first_failed_at: {prev:?} -> {curr:?}"
                    );
                }
            }
            if let Some(c) = next {
                assert!(c.first_failed_at > 0);
                assert!(c.last_failed_at >= c.first_failed_at);
                assert!(c.last_event_at > 0);
                assert!(c.attempts <= 100);
                assert_eq!(c.state == CycleState::Recovered, c.recovered_at.is_some());
                if c.state == CycleState::Open {
                    assert!(
                        c.first_failed_at <= open_deadline,
                        "open cycle moved past open_deadline {open_deadline}: {c:?}"
                    );
                }
                if z_settled && c.state == CycleState::Open {
                    assert_ne!(c.invoice, "in_z", "settled in_z must never reopen: {c:?}");
                }
                if z_settled && status_opened && c.state == CycleState::Open {
                    assert_ne!(c.invoice, "in_z");
                    assert!(c.first_failed_at >= 4, "stale in_z crossed floor_at: {c:?}");
                }
                if a_recorded && c.state == CycleState::Open {
                    assert!(
                        c.first_failed_at <= 4,
                        "grace moved past recorded unpaid in_a: {c:?}"
                    );
                }
                if c.state == CycleState::Open && c.invoice != UNKNOWN && c.floor_at > 0 {
                    assert!(
                        c.first_failed_at > c.floor_at,
                        "tracked cycle crossed floor_at: {c:?}"
                    );
                }
            }
        }

        fn apply_settled_z_event(cycle: &Option<Cycle>, event: u8) -> Option<Cycle> {
            let transition = match event {
                0 => Cycle::failed(cycle.as_ref(), "in_z", 1, 1, 1),
                1 => Cycle::failed(cycle.as_ref(), "in_z", 1, 2, 2),
                2 => Cycle::paid(cycle.as_ref(), "in_z", 2),
                3 => Cycle::failed(cycle.as_ref(), "in_a", 4, 4, 1),
                4 => Cycle::failed(cycle.as_ref(), "in_b", 6, 7, 1),
                5 => Cycle::paid(cycle.as_ref(), "in_b", 7),
                _ => unreachable!(),
            };
            match transition {
                Transition::Apply(next) => Some(next),
                Transition::Ignore => cycle.clone(),
            }
        }

        for not_before in [0u64, 3u64] {
            let mut visited = BTreeSet::new();
            let mut queue = VecDeque::new();
            let settled_start = match Cycle::paid(None, "in_z", 2) {
                Transition::Apply(cycle) => Some(cycle),
                Transition::Ignore => unreachable!(),
            };
            visited.insert(Snapshot {
                cycle: key(&settled_start),
                receipts: 1 << 2,
                z_settled: true,
                open_deadline: 0,
                a_recorded: false,
                status_opened: false,
            });
            queue.push_back((settled_start, 1u16 << 2, true, 0u64, false, false));

            while let Some((cycle, receipts, z_settled, open_deadline, a_recorded, status_opened)) =
                queue.pop_front()
            {
                for event in 0..6u8 {
                    let bit = 1u16 << event;
                    if receipts & bit != 0 {
                        let replayed = apply_settled_z_event(&cycle, event);
                        let (rep_deadline, rep_a) =
                            track_open(&cycle, &replayed, open_deadline, a_recorded);
                        check_invariants(
                            &cycle,
                            &replayed,
                            z_settled,
                            rep_deadline,
                            rep_a,
                            status_opened,
                        );
                        assert_eq!(
                            apply_settled_z_event(&replayed, event),
                            replayed,
                            "repeated post-pruning replay of event {event} must converge"
                        );
                        continue;
                    }
                    let next_cycle = apply_settled_z_event(&cycle, event);
                    let (next_deadline, next_a) =
                        track_open(&cycle, &next_cycle, open_deadline, a_recorded);
                    check_invariants(
                        &cycle,
                        &next_cycle,
                        z_settled,
                        next_deadline,
                        next_a,
                        status_opened,
                    );
                    assert_eq!(
                        apply_settled_z_event(&next_cycle, event),
                        next_cycle,
                        "immediate duplicate of event {event} must be idempotent"
                    );
                    let next_receipts = receipts | bit;
                    let snap = Snapshot {
                        cycle: key(&next_cycle),
                        receipts: next_receipts,
                        z_settled,
                        open_deadline: next_deadline,
                        a_recorded: next_a,
                        status_opened,
                    };
                    if visited.insert(snap) {
                        queue.push_back((
                            next_cycle,
                            next_receipts,
                            z_settled,
                            next_deadline,
                            next_a,
                            status_opened,
                        ));
                    }
                }

                if !status_opened {
                    let next_cycle = match Cycle::status_only(cycle.as_ref(), 5, not_before) {
                        Transition::Apply(next) => Some(next),
                        Transition::Ignore => cycle.clone(),
                    };
                    let (next_deadline, next_a) =
                        track_open(&cycle, &next_cycle, open_deadline, a_recorded);
                    check_invariants(&cycle, &next_cycle, z_settled, next_deadline, next_a, true);
                    let repeat = match Cycle::status_only(next_cycle.as_ref(), 5, not_before) {
                        Transition::Apply(next) => Some(next),
                        Transition::Ignore => next_cycle.clone(),
                    };
                    assert_eq!(repeat, next_cycle, "status_only must be idempotent");
                    let snap = Snapshot {
                        cycle: key(&next_cycle),
                        receipts,
                        z_settled,
                        open_deadline: next_deadline,
                        a_recorded: next_a,
                        status_opened: true,
                    };
                    if visited.insert(snap) {
                        queue.push_back((
                            next_cycle,
                            receipts,
                            z_settled,
                            next_deadline,
                            next_a,
                            true,
                        ));
                    }
                }
            }

            assert!(
                visited.len() >= 100,
                "expected broad 3-invoice reachable state space, saw {}",
                visited.len()
            );
        }

        fn apply_unpaid_three_invoice_event(cycle: &Option<Cycle>, event: u8) -> Option<Cycle> {
            let transition = match event {
                0 => Cycle::failed(cycle.as_ref(), "in_z", 1, 1, 1),
                1 => Cycle::failed(cycle.as_ref(), "in_a", 4, 4, 1),
                2 => Cycle::failed(cycle.as_ref(), "in_b", 6, 6, 1),
                3 => Cycle::paid(cycle.as_ref(), "in_z", 5),
                _ => unreachable!(),
            };
            match transition {
                Transition::Apply(next) => Some(next),
                Transition::Ignore => cycle.clone(),
            }
        }

        let mut visited = BTreeSet::new();
        let mut queue = VecDeque::new();
        visited.insert(Snapshot {
            cycle: None,
            receipts: 0,
            z_settled: false,
            open_deadline: 0,
            a_recorded: false,
            status_opened: false,
        });
        queue.push_back((None::<Cycle>, 0u16, false, 0u64, false, false));

        while let Some((cycle, receipts, z_settled, open_deadline, a_recorded, status_opened)) =
            queue.pop_front()
        {
            for event in 0..4u8 {
                let bit = 1u16 << event;
                if receipts & bit != 0 {
                    let replayed = apply_unpaid_three_invoice_event(&cycle, event);
                    let (rep_deadline, rep_a) =
                        track_open(&cycle, &replayed, open_deadline, a_recorded);
                    check_invariants(
                        &cycle,
                        &replayed,
                        z_settled,
                        rep_deadline,
                        rep_a,
                        status_opened,
                    );
                    continue;
                }
                let next_cycle = apply_unpaid_three_invoice_event(&cycle, event);
                let (next_deadline, next_a) =
                    track_open(&cycle, &next_cycle, open_deadline, a_recorded);
                check_invariants(
                    &cycle,
                    &next_cycle,
                    z_settled,
                    next_deadline,
                    next_a,
                    status_opened,
                );
                let next_receipts = receipts | bit;
                let snap = Snapshot {
                    cycle: key(&next_cycle),
                    receipts: next_receipts,
                    z_settled,
                    open_deadline: next_deadline,
                    a_recorded: next_a,
                    status_opened,
                };
                if visited.insert(snap) {
                    queue.push_back((
                        next_cycle,
                        next_receipts,
                        z_settled,
                        next_deadline,
                        next_a,
                        status_opened,
                    ));
                }
            }
        }
        assert!(
            visited.len() >= 20,
            "expected broad unpaid 3-invoice reachable state space, saw {}",
            visited.len()
        );

        for pay_a_first in [true, false] {
            let Transition::Apply(status) = Cycle::status_only(None, 8, 0) else {
                panic!("status_only opens");
            };
            let after_both = if pay_a_first {
                assert_eq!(Cycle::paid(Some(&status), "in_a", 7), Transition::Ignore);
                let Transition::Apply(adopted) = Cycle::failed(Some(&status), "in_b", 6, 6, 1)
                else {
                    panic!("in_b failure must be adopted after older in_a payment");
                };
                adopted
            } else {
                let Transition::Apply(adopted) = Cycle::failed(Some(&status), "in_b", 6, 6, 1)
                else {
                    panic!("in_b failure must be adopted");
                };
                assert_eq!(Cycle::paid(Some(&adopted), "in_a", 7), Transition::Ignore);
                adopted
            };
            assert_eq!(after_both.invoice, "in_b");
            assert_eq!(after_both.first_failed_at, 6);
            let Transition::Apply(recovered) = Cycle::paid(Some(&after_both), "in_b", 7) else {
                panic!("paying in_b below status_only clock must recover");
            };
            assert_eq!(recovered.state, CycleState::Recovered);
        }
    }

    #[test]
    fn replayed_floor_payment_after_pruning_never_resets_unpaid_a_and_b() {
        let Transition::Apply(z_paid) = Cycle::paid(None, "in_z", T + DAY) else {
            panic!("Z payment creates a recovered cycle");
        };
        let Transition::Apply(a_failed) = Cycle::failed(
            Some(&z_paid),
            "in_a",
            T + 30 * DAY + 100,
            T + 30 * DAY + 100,
            1,
        ) else {
            panic!("A failure opens a new cycle");
        };
        assert_eq!(a_failed.floor_at, T + DAY);
        let Transition::Apply(b_failed) =
            Cycle::failed(Some(&a_failed), "in_b", T + 60 * DAY, T + 60 * DAY + 100, 1)
        else {
            panic!("B failure joins the open cycle");
        };
        assert_eq!(b_failed.first_failed_at, T + 30 * DAY + 100);
        assert_eq!(
            Cycle::paid(Some(&b_failed), "in_z", T + DAY),
            Transition::Ignore,
            "replayed payment Z at floor_at must not advance first_failed_at"
        );
        assert_eq!(
            b_failed.phase(&DunningPolicy::default(), T + 60 * DAY + 100),
            Some(Phase::Lapsed)
        );
    }

    #[test]
    fn delayed_older_payment_before_b_renewal_never_moves_grace_past_unpaid_a() {
        let Transition::Apply(z_failed) = Cycle::failed(None, "in_z", T, T, 1) else {
            panic!("Z fails");
        };
        let Transition::Apply(a_failed) =
            Cycle::failed(Some(&z_failed), "in_a", T + 30 * DAY, T + 30 * DAY, 1)
        else {
            panic!("A fails unpaid");
        };
        let Transition::Apply(b_failed) =
            Cycle::failed(Some(&a_failed), "in_b", T + 60 * DAY, T + 60 * DAY, 1)
        else {
            panic!("B fails unpaid");
        };
        assert_eq!(b_failed.first_failed_at, T);
        assert_eq!(
            Cycle::paid(Some(&b_failed), "in_z", T + 60 * DAY - 3600),
            Transition::Ignore,
            "delayed payment of Z 1h before B must not advance grace past unpaid A"
        );
        assert_eq!(
            b_failed.phase(&DunningPolicy::default(), T + 60 * DAY),
            Some(Phase::Lapsed)
        );
    }

    #[test]
    fn status_only_does_not_discard_newer_failure_predating_older_payment() {
        let b_failed_at = T + 30 * DAY;
        let a_paid_at = T + 30 * DAY + 3600;
        let status_at = T + 30 * DAY + 7200;
        let b_paid_at = T + 30 * DAY + 10_000;

        let Transition::Apply(status) = Cycle::status_only(None, status_at, 0) else {
            panic!("reconciliation opens status-only cycle");
        };
        assert_eq!(
            Cycle::paid(Some(&status), "in_a", a_paid_at),
            Transition::Ignore,
            "older invoice payment must not raise floor_at on a status-only cycle"
        );
        let Transition::Apply(adopted_b) =
            Cycle::failed(Some(&status), "in_b", b_failed_at, b_failed_at, 1)
        else {
            panic!("delayed newer failure B must be adopted");
        };
        assert_eq!(adopted_b.invoice, "in_b");
        assert_eq!(adopted_b.first_failed_at, b_failed_at);
        let Transition::Apply(recovered) = Cycle::paid(Some(&adopted_b), "in_b", b_paid_at) else {
            panic!("paying B must recover the adopted cycle");
        };
        assert_eq!(recovered.state, CycleState::Recovered);
    }

    #[test]
    fn single_row_schema_makes_paid_in_a_and_unpaid_in_a_histories_indistinguishable() {
        let Transition::Apply(h1_a) = Cycle::failed(None, "in_a", T, T, 1) else {
            panic!("H1: in_a fails");
        };
        let Transition::Apply(h1_b) =
            Cycle::failed(Some(&h1_a), "in_b", T + 60 * DAY, T + 60 * DAY, 1)
        else {
            panic!("H1: in_b fails");
        };

        let Transition::Apply(h2_z) = Cycle::failed(None, "in_z", T, T, 1) else {
            panic!("H2: in_z fails");
        };
        let Transition::Apply(h2_a) =
            Cycle::failed(Some(&h2_z), "in_a", T + 30 * DAY, T + 30 * DAY, 1)
        else {
            panic!("H2: in_a fails unpaid");
        };
        let Transition::Apply(h2_b) =
            Cycle::failed(Some(&h2_a), "in_b", T + 60 * DAY, T + 60 * DAY, 1)
        else {
            panic!("H2: in_b fails");
        };

        assert_eq!(h1_b, h2_b);
    }

    #[test]
    fn status_only_schema_makes_stale_and_newer_failure_histories_indistinguishable() {
        let Transition::Apply(s1_status) = Cycle::status_only(None, T + 30 * DAY + 7200, 0) else {
            panic!("S1 opens status-only");
        };
        let Transition::Apply(s2_status) = Cycle::status_only(None, T + 30 * DAY + 7200, 0) else {
            panic!("S2 opens status-only");
        };
        assert_eq!(s1_status, s2_status);
        assert_eq!(
            Cycle::paid(Some(&s1_status), "in_a", T + 3600),
            Transition::Ignore
        );
        assert_eq!(
            Cycle::paid(Some(&s2_status), "in_a", T + 30 * DAY + 3600),
            Transition::Ignore
        );
    }

    #[test]
    fn payment_of_tracked_invoice_recovers_after_status_only_or_older_retry() {
        let Transition::Apply(status) = Cycle::status_only(None, T + 100, 0) else {
            panic!("opens status-only cycle");
        };
        let Transition::Apply(adopted) = Cycle::failed(Some(&status), "in_b", T, T, 1) else {
            panic!("adopts in_b");
        };
        let Transition::Apply(recovered) = Cycle::paid(Some(&adopted), "in_b", T + 50) else {
            panic!("payment of in_b recovers even below status_only clock");
        };
        assert_eq!(recovered.state, CycleState::Recovered);
        assert_eq!(recovered.last_event_at, T + 100);
        assert_eq!(recovered.recovered_at, Some(T + 50));

        let Transition::Apply(with_b) =
            Cycle::failed(Some(&open()), "in_b", T + 30 * DAY, T + 30 * DAY, 1)
        else {
            panic!("tracks in_b");
        };
        let Transition::Apply(after_old_retry) =
            Cycle::failed(Some(&with_b), "in_a", T, T + 30 * DAY + 100, 2)
        else {
            panic!("records older retry");
        };
        let Transition::Apply(recovered_b) =
            Cycle::paid(Some(&after_old_retry), "in_b", T + 30 * DAY + 50)
        else {
            panic!("payment of in_b recovers after older invoice retry");
        };
        assert_eq!(recovered_b.state, CycleState::Recovered);
        assert_eq!(recovered_b.last_event_at, T + 30 * DAY + 100);
        assert_eq!(recovered_b.recovered_at, Some(T + 30 * DAY + 50));
    }

    #[test]
    fn close_before_and_zero_timestamp_boundaries_preserve_store_constraints() {
        assert_eq!(Cycle::failed(None, "in_a", 0, 0, 1), Transition::Ignore);
        assert_eq!(Cycle::paid(None, "in_a", 0), Transition::Ignore);
        let Transition::Apply(closed_zero) = Cycle::closed(None, 0) else {
            panic!("closes with clamped positive timestamp");
        };
        assert!(closed_zero.first_failed_at > 0 && closed_zero.last_event_at > 0);
        assert!(closed_zero.recovered_at.is_some());

        let old = open();
        let closed = old.clone().close_before(T + 1);
        assert_eq!(closed.state, CycleState::Recovered);
        assert_eq!(closed.last_event_at, T + 1);
        assert_eq!(closed.recovered_at, Some(T + 1));
        assert_eq!(old.clone().close_before(T), old);
        assert_eq!(old.clone().close_before(0), old);
    }
}
