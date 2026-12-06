//! Failed-renewal handling: retry schedule, grace period, read-only access.
//!
//! Pure policy and state transitions. Persistence, Stripe delivery and request IDs
//! belong to the account API. Exports are never withdrawn by a failed renewal.

use serde::{Deserialize, Serialize};

const DAY: u64 = 86_400;

/// The invoice of a cycle opened from the subscription's past-due status alone.
pub const UNKNOWN: &str = "unknown";

/// Days after the first failed payment, measured from that failure.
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
    /// Payment failed. Access is unchanged while retries run.
    Retrying,
    /// Retries and grace ended. The member can read and export, not write.
    ReadOnly,
    /// Paid access has ended. Export rights stay.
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
    /// before this time: the clock of the closed cycle it replaced, which already
    /// accounts for every payment up to then.
    pub floor_at: u64,
    pub first_failed_at: u64,
    pub last_failed_at: u64,
    pub last_event_at: u64,
    pub attempts: u32,
    pub recovered_at: Option<u64>,
}

/// What a webhook event did to the stored cycle.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Transition {
    /// Store this cycle.
    Apply(Cycle),
    /// The event carries nothing new. Record its delivery only.
    Ignore,
}

impl Cycle {
    /// `invoice.payment_failed`. `created` is the Stripe event time and `invoice_created`
    /// the invoice's own creation time. Events older than the stored cycle cannot reopen
    /// it, and a later cycle begins after recovery. The cycle follows the invoice created
    /// last, so neither paying an older invoice nor a failing retry of one switches it.
    pub fn failed(
        previous: Option<&Self>,
        invoice: &str,
        invoice_created: u64,
        created: u64,
        attempts: u32,
    ) -> Transition {
        match previous {
            // A cycle opened from the subscription's status alone takes the real invoice
            // whatever order the events arrive in, unless the failure predates the closed
            // cycle it replaced: that invoice was already settled.
            Some(cycle) if cycle.state == CycleState::Open && cycle.invoice == UNKNOWN => {
                if created < cycle.floor_at {
                    return Transition::Ignore;
                }
                Transition::Apply(Self {
                    invoice: invoice.to_owned(),
                    invoice_created_at: invoice_created,
                    first_failed_at: created.min(cycle.first_failed_at),
                    last_failed_at: created.max(cycle.last_failed_at),
                    last_event_at: created.max(cycle.last_event_at),
                    attempts: attempts.max(cycle.attempts),
                    ..cycle.clone()
                })
            }
            Some(cycle) if created < cycle.last_event_at => Transition::Ignore,
            Some(cycle) if cycle.state == CycleState::Open => {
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
            _ => Transition::Apply(Self {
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
        match previous {
            Some(cycle) if cycle.state == CycleState::Open => Transition::Ignore,
            _ => {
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
    /// cycle yet, payment is stored as a closed cycle so a failure that was created
    /// earlier but delivered later cannot open one.
    pub fn paid(previous: Option<&Self>, invoice: &str, created: u64) -> Transition {
        match previous {
            None => Transition::Apply(Self {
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
            // Payment after a closed cycle moves its clock forward, so a failure created
            // earlier but delivered later cannot open a cycle for an invoice already paid.
            Some(cycle)
                if cycle.state == CycleState::Recovered && created > cycle.last_event_at =>
            {
                Transition::Apply(Self {
                    last_event_at: created,
                    ..cycle.clone()
                })
            }
            Some(cycle)
                if cycle.state == CycleState::Open
                    && cycle.invoice == invoice
                    && created >= cycle.last_event_at =>
            {
                Transition::Apply(Self {
                    state: CycleState::Recovered,
                    last_event_at: created,
                    recovered_at: Some(created),
                    ..cycle.clone()
                })
            }
            _ => Transition::Ignore,
        }
    }

    /// The subscription ended or is active again: close any open cycle as of `now`.
    pub fn closed(previous: Option<&Self>, now: u64) -> Transition {
        match previous {
            Some(cycle) if cycle.state == CycleState::Recovered => Transition::Ignore,
            Some(cycle) => Transition::Apply(Self {
                state: CycleState::Recovered,
                last_event_at: now.max(cycle.last_event_at),
                recovered_at: Some(now),
                ..cycle.clone()
            }),
            None => Transition::Apply(Self {
                state: CycleState::Recovered,
                invoice: "none".to_owned(),
                invoice_created_at: 0,
                floor_at: 0,
                first_failed_at: now,
                last_failed_at: now,
                last_event_at: now,
                attempts: 0,
                recovered_at: Some(now),
            }),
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
    pub fn notice(&self, cycle: &Cycle, now: u64, request_id: &str) -> Option<Notice> {
        let phase = cycle.phase(self, now)?;
        Some(Notice {
            code: match phase {
                Phase::Retrying => "payment_failed_retrying",
                Phase::ReadOnly => "payment_failed_read_only",
                Phase::Lapsed => "payment_failed_lapsed",
            },
            phase,
            access: phase.access(),
            exports_kept: true,
            first_failed_at: cycle.first_failed_at,
            next_retry_at: (phase == Phase::Retrying)
                .then(|| self.next_retry_at(cycle.first_failed_at, now))
                .flatten(),
            read_only_at: self.grace_end(cycle.first_failed_at),
            lapses_at: self.lapse_at(cycle.first_failed_at),
            request_id: request_id.to_owned(),
        })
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
        // A failure delivered after payment but created before it is out of order.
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
        // The renewal invoice was paid at T + DAY and closed the cycle. A later plan
        // change fails, so the subscription is past due with no real failure event yet.
        let Transition::Apply(paid) = Cycle::paid(Some(&open()), "in_a", T + DAY) else {
            panic!("payment recovers the cycle");
        };
        let Transition::Apply(status) = Cycle::status_only(Some(&paid), T + 40 * DAY, 0) else {
            panic!("opens");
        };
        assert_eq!(status.floor_at, T + DAY);
        // The first failure of the paid invoice is delivered now, created before payment.
        assert_eq!(
            Cycle::failed(Some(&status), "in_a", T, T + 100, 1),
            Transition::Ignore
        );
        // A genuinely newer failure still fills in the invoice and the true start.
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
        // A failure of an invoice paid before the switch-on stays ignored.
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
        // Invoice `in_a` (created at T) retries after the newer invoice failed.
        let Transition::Apply(retry) = Cycle::failed(Some(&both), "in_a", T, T + 30 * DAY + DAY, 3)
        else {
            panic!("the retry is a failure that still counts as an event");
        };
        assert_eq!(retry.invoice, "in_b");
        assert_eq!(retry.invoice_created_at, T + 30 * DAY - 50);
        assert_eq!(retry.attempts, 1);
        assert_eq!(retry.last_event_at, T + 30 * DAY + DAY);
        assert_eq!(retry.first_failed_at, T);
        // Paying the older invoice still does not end the cycle.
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
}
