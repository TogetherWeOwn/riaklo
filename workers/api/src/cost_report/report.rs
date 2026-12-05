use std::collections::BTreeMap;

use chrono::{Datelike, Days, NaiveDate};
use serde::{Deserialize, Serialize};
use suite_core::billing::{Catalog, Entitlements, Subscriptions};

use crate::billing::Plan;

use super::{invalid, Result};

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Metric {
    StoredGb,
    DownloadedGb,
    WorkerRequests,
    WorkerCpuMs,
    D1RowsRead,
    D1RowsWritten,
    KvReads,
    KvWrites,
    KvDeletes,
    KvLists,
    LogsGb,
}

pub(super) const METRICS: [Metric; 11] = {
    use Metric::*;
    [
        StoredGb,
        DownloadedGb,
        WorkerRequests,
        WorkerCpuMs,
        D1RowsRead,
        D1RowsWritten,
        KvReads,
        KvWrites,
        KvDeletes,
        KvLists,
        LogsGb,
    ]
};

pub(super) type Usage = BTreeMap<Metric, f64>;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct Window {
    pub start: NaiveDate,
    pub end: NaiveDate,
}

impl Window {
    pub fn from_end(end: NaiveDate, days: u64) -> Result<Self> {
        let start = end.checked_sub_days(Days::new(days)).ok_or_else(invalid)?;
        Ok(Self { start, end })
    }

    pub fn month_to_date(end: NaiveDate) -> Result<Self> {
        let last = end.pred_opt().ok_or_else(invalid)?;
        let start = last.with_day(1).ok_or_else(invalid)?;
        Ok(Self { start, end })
    }

    pub fn dates(self) -> impl Iterator<Item = NaiveDate> {
        self.start
            .iter_days()
            .take_while(move |&day| day < self.end)
    }

    fn fraction(self) -> f64 {
        self.dates().map(|day| 1.0 / month_days(day)).sum()
    }
}

fn month_days(day: NaiveDate) -> f64 {
    f64::from(day.num_days_in_month())
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(untagged)]
pub(super) enum CohortPlan {
    Evaluation(Evaluation),
    Paid(Plan),
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Evaluation {
    DriveEvaluation,
}

impl CohortPlan {
    pub fn key(self) -> &'static str {
        match self {
            Self::Evaluation(_) => "drive_evaluation",
            Self::Paid(plan) => plan.key(),
        }
    }

    fn offer(self, catalog: &Catalog) -> Result<Entitlements> {
        match self {
            Self::Evaluation(_) => catalog
                .resolve(&Subscriptions {
                    drive_evaluation: true,
                    ..Subscriptions::default()
                })
                .map_err(|_| invalid()),
            Self::Paid(plan) => plan.entitlements(catalog).ok_or_else(invalid),
        }
    }

    fn benchmark_usage(self, included_gb: f64, stress: bool) -> (f64, f64) {
        // Decimal GB from the plan's Milestone 3 reprice workload table.
        match (self, stress) {
            (Self::Paid(Plan::Docs), false) => (0.000561, 0.001056),
            (Self::Paid(Plan::Docs), true) => (0.364441, 0.031688),
            (Self::Paid(Plan::Sheets), false) => (0.000792, 0.001490),
            (Self::Paid(Plan::Sheets), true) => (0.514102, 0.044700),
            (Self::Paid(Plan::Bundle), false) => (2.001353, 1.002546),
            (_, true) => (included_gb, included_gb),
            (_, false) => (included_gb.min(2.0), 1.0),
        }
    }
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Cohort {
    active_members: u64,
    revenue_cents: u64,
    // Attributed volume in a common unit per metric. An omitted or all-zero
    // metric uses active-member share for that resource.
    usage_weights: Usage,
}

pub(super) type Cohorts = BTreeMap<CohortPlan, Cohort>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Rates {
    kofra_storage_usd_per_gb_month: f64,
    kofra_monthly_minimum_usd: f64,
    kofra_excess_download_usd_per_gb: f64,
    kofra_included_download_multiple: f64,
}

impl Rates {
    pub fn validate(&self) -> Result<()> {
        valid_value(self.kofra_storage_usd_per_gb_month)?;
        valid_value(self.kofra_monthly_minimum_usd)?;
        valid_value(self.kofra_excess_download_usd_per_gb)?;
        valid_value(self.kofra_included_download_multiple)
    }

    fn kofra_costs(&self, usage: &Usage, fraction: f64, stress: bool) -> [(Metric, f64); 2] {
        use Metric::*;
        let stored = amount(usage, StoredGb);
        let storage_usd = (stored * self.kofra_storage_usd_per_gb_month)
            .max(self.kofra_monthly_minimum_usd)
            * fraction;
        // The stress benchmark assumes other transfers have consumed the allowance.
        let allowance = if stress {
            0.0
        } else {
            stored * self.kofra_included_download_multiple * fraction
        };
        let excess = (amount(usage, DownloadedGb) - allowance).max(0.0);
        [
            (StoredGb, storage_usd),
            (DownloadedGb, excess * self.kofra_excess_download_usd_per_gb),
        ]
    }

    fn benchmark(&self, (stored_gb, downloaded_gb): (f64, f64), members: u64, stress: bool) -> f64 {
        use Metric::*;
        let (scenario, d1_gb, kv_gb) = if stress {
            (
                [
                    (WorkerRequests, 20_000.0),
                    (WorkerCpuMs, 240_000.0),
                    (D1RowsRead, 100_000.0),
                    (D1RowsWritten, 60_000.0),
                    (KvReads, 30_000.0),
                    (KvWrites, 2_000.0),
                    (LogsGb, 0.08),
                ],
                0.020,
                0.002,
            )
        } else {
            (
                [
                    (WorkerRequests, 1_000.0),
                    (WorkerCpuMs, 3_000.0),
                    (D1RowsRead, 5_000.0),
                    (D1RowsWritten, 500.0),
                    (KvReads, 1_000.0),
                    (KvWrites, 25.0),
                    (LogsGb, 0.001),
                ],
                0.001,
                0.0002,
            )
        };
        let members = members as f64;
        let usage: Usage = scenario
            .into_iter()
            .chain([(StoredGb, stored_gb), (DownloadedGb, downloaded_gb)])
            .map(|(metric, units)| (metric, units * members))
            .collect();
        let metered = cloudflare_costs(&usage, 1.0)
            .chain(self.kofra_costs(&usage, 1.0, stress))
            .map(|(_, usd)| usd)
            .sum::<f64>();
        // The plan budgets D1 and KV storage. The daily analytics inputs
        // measure operations for these services.
        let metadata =
            (d1_gb * members - 5.0).max(0.0) * 0.75 + (kv_gb * members - 1.0).max(0.0) * 0.50;
        (WORKERS_MONTHLY_BASE_USD + metered + metadata) / members
    }
}

const WORKERS_MONTHLY_BASE_USD: f64 = 5.0;

fn cloudflare_costs(usage: &Usage, fraction: f64) -> impl Iterator<Item = (Metric, f64)> + '_ {
    use Metric::*;
    usage.iter().filter_map(move |(&metric, &units)| {
        let over = |allowance: f64| (units - (allowance * fraction)).max(0.0);
        let cost = match metric {
            StoredGb | DownloadedGb => return None,
            WorkerRequests => over(10_000_000.0) * 0.30 / 1e6,
            WorkerCpuMs => over(30_000_000.0) * 0.02 / 1e6,
            D1RowsRead => over(25e9) * 0.001 / 1e6,
            D1RowsWritten => over(50e6) / 1e6,
            KvReads => over(10e6) * 0.50 / 1e6,
            KvWrites | KvDeletes | KvLists => over(1e6) * 5.0 / 1e6,
            LogsGb => {
                let retained_gb_month = units * 7.0 / 30.0;
                over(50.0) * 0.25 + (retained_gb_month - 10.0 * fraction).max(0.0) * 0.10
            }
        };
        Some((metric, cost))
    })
}

fn amount(usage: &Usage, metric: Metric) -> f64 {
    usage.get(&metric).copied().unwrap_or_default()
}

pub(super) fn valid_value(value: f64) -> Result<()> {
    if !value.is_finite() || !(0.0..=9e15).contains(&value) {
        return Err(invalid());
    }
    Ok(())
}

pub(super) fn total_usage(window: Window, days: &BTreeMap<NaiveDate, Usage>) -> Result<Usage> {
    let mut total = Usage::new();
    for day in window.dates() {
        let row = days.get(&day).ok_or_else(invalid)?;
        for metric in METRICS {
            let value = *row.get(&metric).ok_or_else(invalid)?;
            valid_value(value)?;
            *total.entry(metric).or_default() += value;
        }
    }
    *total.entry(Metric::StoredGb).or_default() /= window.dates().count() as f64;
    Ok(total)
}

#[derive(Serialize)]
pub(super) struct Totals {
    pub active_members: u64,
    pub usage: Usage,
    pub usage_per_active_member: Option<Usage>,
    pub infra_usd: f64,
    pub infra_usd_per_active_member: Option<f64>,
    pub revenue_cents: u64,
    pub infra_percent_of_revenue: Option<f64>,
    pub investigate: bool,
}

impl Totals {
    fn new(active_members: u64, usage: Usage, infra_usd: f64, revenue_cents: u64) -> Self {
        let per_member = |value| value / active_members as f64;
        let has_members = active_members > 0;
        let threshold = revenue_cents as f64;
        // Allow only for floating-point summation error at the exact boundary.
        let at_or_over = threshold - infra_usd * 250.0 <= threshold * f64::EPSILON * 16.0;
        Self {
            active_members,
            usage_per_active_member: has_members.then(|| {
                usage
                    .iter()
                    .map(|(&key, &value)| (key, per_member(value)))
                    .collect()
            }),
            usage,
            infra_usd,
            infra_usd_per_active_member: has_members.then(|| per_member(infra_usd)),
            revenue_cents,
            infra_percent_of_revenue: (revenue_cents > 0)
                .then(|| infra_usd * 10_000.0 / revenue_cents as f64),
            investigate: revenue_cents > 0 && at_or_over,
        }
    }
}

#[derive(Serialize)]
pub(super) struct PlanReport {
    pub catalog_monthly_cents: u64,
    pub included_storage_bytes: u64,
    pub weekly: Totals,
    pub projected_month_usd_per_active_member: Option<f64>,
    pub floor_usd_per_active_member: Option<f64>,
    pub ceiling_usd_per_active_member: Option<f64>,
    pub projected_below_floor: bool,
    pub projected_over_ceiling: bool,
}

#[derive(Serialize)]
pub(super) struct Report {
    pub week_start: NaiveDate,
    pub through_exclusive: NaiveDate,
    pub projection_month_start: NaiveDate,
    pub catalog_payg_microusd_per_gb_month: u64,
    pub weekly: Totals,
    pub plans: BTreeMap<CohortPlan, PlanReport>,
}

struct Allocation {
    fleet: Totals,
    plans: BTreeMap<CohortPlan, Totals>,
}

fn allocate(
    cohorts: &Cohorts,
    usage: Usage,
    fraction: f64,
    kofra_costs: impl IntoIterator<Item = (Metric, f64)>,
) -> Result<Allocation> {
    let mut members = 0u64;
    let mut revenue = 0u64;
    let mut weights = Usage::new();
    for cohort in cohorts.values() {
        members = members
            .checked_add(cohort.active_members)
            .ok_or_else(invalid)?;
        revenue = revenue
            .checked_add(cohort.revenue_cents)
            .ok_or_else(invalid)?;
        for (&metric, &weight) in &cohort.usage_weights {
            valid_value(weight)?;
            *weights.entry(metric).or_default() += weight;
        }
    }

    let base = WORKERS_MONTHLY_BASE_USD * fraction;
    let costs: Usage = cloudflare_costs(&usage, fraction)
        .chain(kofra_costs)
        .collect();
    let mut plans = BTreeMap::new();
    for (&plan, cohort) in cohorts {
        let member_share = if members > 0 {
            cohort.active_members as f64 / members as f64
        } else {
            0.0
        };
        let mut plan_usage = Usage::new();
        let mut plan_cost = base * member_share;
        for (&metric, &units) in &usage {
            let weight = amount(&weights, metric);
            let share = if weight > 0.0 {
                amount(&cohort.usage_weights, metric) / weight
            } else {
                member_share
            };
            plan_usage.insert(metric, units * share);
            plan_cost += costs[&metric] * share;
        }
        plans.insert(
            plan,
            Totals::new(
                cohort.active_members,
                plan_usage,
                plan_cost,
                cohort.revenue_cents,
            ),
        );
    }
    Ok(Allocation {
        fleet: Totals::new(members, usage, base + costs.values().sum::<f64>(), revenue),
        plans,
    })
}

pub(super) fn build(
    end: NaiveDate,
    days: &BTreeMap<NaiveDate, Usage>,
    weekly: &Cohorts,
    month_to_date: &Cohorts,
    catalog: &Catalog,
    rates: &Rates,
) -> Result<Report> {
    rates.validate()?;
    let week = Window::from_end(end, 7)?;
    let month = Window::month_to_date(end)?;
    let recent = Window {
        start: week.start.max(month.start),
        end,
    };
    let recent_usage = total_usage(recent, days)?;
    let recent_storage = recent_usage[&Metric::StoredGb];
    let mut weekly_kofra: Usage = rates
        .kofra_costs(&recent_usage, recent.fraction(), false)
        .into();
    let weekly_usage = if recent.start == week.start {
        recent_usage
    } else {
        // The minimum and the allowance apply independently each billing month.
        let prior = Window {
            end: recent.start,
            ..week
        };
        let prior_usage = total_usage(prior, days)?;
        for (metric, usd) in rates.kofra_costs(&prior_usage, prior.fraction(), false) {
            *weekly_kofra.entry(metric).or_default() += usd;
        }
        total_usage(week, days)?
    };
    let weekly = allocate(weekly, weekly_usage, week.fraction(), weekly_kofra)?;
    let mut projected = total_usage(month, days)?;
    let elapsed = (month.dates().count() as f64) / month_days(month.start);
    for (&metric, units) in &mut projected {
        if metric == Metric::StoredGb {
            *units = *units * elapsed + recent_storage * (1.0 - elapsed);
        } else {
            *units /= elapsed;
        }
    }
    let projected_kofra = rates.kofra_costs(&projected, 1.0, false);
    let projected = allocate(month_to_date, projected, 1.0, projected_kofra)?;
    let mut plans = BTreeMap::new();
    // A plan can occur in either window when a week crosses a month boundary.
    for &plan in weekly.plans.keys().chain(projected.plans.keys()) {
        let offer = plan.offer(catalog)?;
        plans.entry(plan).or_insert(offer);
    }
    let mut weekly_plans = weekly.plans;
    let mut projected_plans = projected.plans;
    let by_plan = plans
        .into_iter()
        .map(|(plan, offer)| {
            let stored_gb = offer.included_storage_bytes as f64 / 1e9;
            let estimate = projected_plans
                .remove(&plan)
                .and_then(|row| row.infra_usd_per_active_member);
            let budget = |stress| {
                estimate.map(|_| {
                    rates.benchmark(
                        plan.benchmark_usage(stored_gb, stress),
                        projected.fleet.active_members,
                        stress,
                    )
                })
            };
            let floor = budget(false);
            let ceiling = budget(true);
            (
                plan,
                PlanReport {
                    catalog_monthly_cents: offer.monthly_cents,
                    included_storage_bytes: offer.included_storage_bytes,
                    weekly: weekly_plans.remove(&plan).unwrap_or_else(|| {
                        Totals::new(0, METRICS.map(|m| (m, 0.0)).into(), 0.0, 0)
                    }),
                    projected_month_usd_per_active_member: estimate,
                    floor_usd_per_active_member: floor,
                    ceiling_usd_per_active_member: ceiling,
                    projected_below_floor: estimate
                        .zip(floor)
                        .is_some_and(|(cost, budget)| cost < budget),
                    projected_over_ceiling: estimate
                        .zip(ceiling)
                        .is_some_and(|(cost, budget)| cost > budget),
                },
            )
        })
        .collect();
    Ok(Report {
        week_start: week.start,
        through_exclusive: end,
        projection_month_start: month.start,
        catalog_payg_microusd_per_gb_month: catalog.payg_microusd_per_gb_month,
        weekly: weekly.fleet,
        plans: by_plan,
    })
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::cost_report::SYNTHETIC_CATALOG;

    fn cohorts(input: serde_json::Value) -> Cohorts {
        serde_json::from_value(input).unwrap()
    }

    fn rates() -> Rates {
        Rates {
            kofra_storage_usd_per_gb_month: 0.00749,
            kofra_monthly_minimum_usd: 0.0,
            kofra_excess_download_usd_per_gb: 0.01,
            kofra_included_download_multiple: 3.0,
        }
    }

    #[test]
    fn tenant_kofra_minimum_and_download_allowance_are_independent() {
        let rates = Rates {
            kofra_monthly_minimum_usd: 2.0,
            ..rates()
        };
        let cost = |stored, downloaded, fraction| {
            rates.kofra_costs(
                &[
                    (Metric::StoredGb, stored),
                    (Metric::DownloadedGb, downloaded),
                ]
                .into(),
                fraction,
                false,
            )
        };
        assert_eq!(
            cost(100.0, 300.0, 1.0),
            [(Metric::StoredGb, 2.0), (Metric::DownloadedGb, 0.0)]
        );
        assert_eq!(
            cost(100.0, 340.0, 1.0),
            [(Metric::StoredGb, 2.0), (Metric::DownloadedGb, 0.4)]
        );
        assert_eq!(
            cost(100.0, 95.0, 0.25),
            [(Metric::StoredGb, 0.5), (Metric::DownloadedGb, 0.2)]
        );
        let [(.., storage), (.., downloads)] = cost(1_000.0, 2_999.0, 1.0);
        assert!((storage - 7.49).abs() < 1e-12);
        assert_eq!(downloads, 0.0);
        assert!((rates.benchmark((2.0, 1.0), 100, false) - 0.07).abs() < 1e-12);
    }

    #[test]
    fn original_drive_floor_and_bundle_ceiling_match_the_plan() {
        let rates = rates();
        for (members, stored, downloaded, stress, monthly, per_member) in [
            (100, 2.0, 1.0, false, "6.50", "0.065"),
            (100, 250.0, 250.0, true, "442.25", "4.42"),
            (1_000, 2.0, 1.0, false, "19.98", "0.020"),
            (1_000, 250.0, 250.0, true, "4429.82", "4.43"),
        ] {
            let cost = rates.benchmark((stored, downloaded), members, stress);
            assert_eq!(format!("{:.2}", cost * members as f64), monthly);
            if stress {
                assert_eq!(format!("{cost:.2}"), per_member);
            } else {
                assert_eq!(format!("{cost:.3}"), per_member);
            }
        }
    }

    #[test]
    fn report_uses_v2_catalog_prices_and_repriced_plan_bounds() {
        use suite_core::billing::App;

        let mut catalog = Catalog::from_json(SYNTHETIC_CATALOG).unwrap();
        catalog.launched_apps.extend([App::Docs, App::Sheets]);
        let end = "2026-12-08".parse().unwrap();
        let window = Window::from_end(end, 7).unwrap();
        let usage = window
            .dates()
            .map(|day| (day, METRICS.map(|metric| (metric, 0.0)).into()))
            .collect();
        for (key, cents, gb, expected) in [
            (
                "docs",
                500,
                10,
                [("0.0500", "0.0530"), ("0.0050", "0.0604")],
            ),
            (
                "sheets",
                500,
                10,
                [("0.0500", "0.0543"), ("0.0050", "0.0616")],
            ),
            (
                "bundle",
                1200,
                250,
                [("0.0650", "4.4225"), ("0.0200", "4.4298")],
            ),
            (
                "drive",
                600,
                100,
                [("0.0650", "1.7990"), ("0.0200", "1.8063")],
            ),
            (
                "drive_evaluation",
                0,
                5,
                [("0.0650", "0.1375"), ("0.0200", "0.1448")],
            ),
        ] {
            for (members, (floor, ceiling)) in [100, 1_000].into_iter().zip(expected) {
                let cohorts = cohorts(json!({
                    key: {"active_members": members, "revenue_cents": 0, "usage_weights": {}}
                }));
                let report = build(end, &usage, &cohorts, &cohorts, &catalog, &rates()).unwrap();
                let plan = report.plans.values().next().unwrap();
                assert_eq!(report.catalog_payg_microusd_per_gb_month, 50_000);
                assert_eq!(plan.catalog_monthly_cents, cents, "{key}");
                assert_eq!(plan.included_storage_bytes, gb * 1_000_000_000, "{key}");
                assert_eq!(
                    format!("{:.4}", plan.floor_usd_per_active_member.unwrap()),
                    floor,
                    "{key}"
                );
                assert_eq!(
                    format!("{:.4}", plan.ceiling_usd_per_active_member.unwrap()),
                    ceiling,
                    "{key}"
                );
            }
        }
    }

    #[test]
    fn report_conserves_allocated_usage_and_projects_into_the_last_observed_month() {
        let catalog = Catalog::from_json(SYNTHETIC_CATALOG).unwrap();
        let end = "2026-02-02".parse().unwrap();
        let window = Window::from_end(end, 7).unwrap();
        let usage = window
            .dates()
            .map(|day| {
                let mut usage: Usage = METRICS.map(|metric| (metric, 0.0)).into();
                let feb = day.month() == 2;
                usage.insert(Metric::StoredGb, if feb { 200.0 } else { 100.0 });
                usage.insert(Metric::DownloadedGb, if feb { 4_000.0 } else { 5.0 });
                usage.insert(Metric::WorkerRequests, 600_000.0);
                (day, usage)
            })
            .collect();

        let week = cohorts(json!({
            "bundle": {"active_members": 10, "revenue_cents": 1200, "usage_weights": {"downloaded_gb": 3}},
            "drive": {"active_members": 5, "revenue_cents": 2000, "usage_weights": {"downloaded_gb": 1}}
        }));
        let month = cohorts(json!({
            "bundle": {"active_members": 8, "revenue_cents": 1000, "usage_weights": {}},
            "drive_evaluation": {"active_members": 3, "revenue_cents": 0, "usage_weights": {}}
        }));
        let report = build(end, &usage, &week, &month, &catalog, &rates()).unwrap();
        let bundle = &report.plans[&CohortPlan::Paid(Plan::Bundle)];
        let drive = &report.plans[&CohortPlan::Paid(Plan::Drive)];
        let evaluation = &report.plans[&CohortPlan::Evaluation(Evaluation::DriveEvaluation)];
        assert_eq!(report.projection_month_start.to_string(), "2026-02-01");
        assert_eq!(report.weekly.active_members, 15);
        assert_eq!(report.weekly.usage[&Metric::StoredGb], 800.0 / 7.0);
        assert_eq!(report.weekly.usage[&Metric::DownloadedGb], 4_030.0);
        assert_eq!(bundle.weekly.usage[&Metric::DownloadedGb], 3_022.5);
        let week_fraction = 6.0 / 31.0 + 1.0 / 28.0;
        // January's unused download allowance cannot offset February's downloads.
        let feb_download_cost = (4_000.0 - 200.0 * 3.0 / 28.0) * 0.01;
        let storage_cost = (100.0 * 6.0 / 31.0 + 200.0 / 28.0) * 0.00749;
        let worker_cost = 5.0 * week_fraction + (4.2 - 10.0 * week_fraction) * 0.30;
        assert!(
            (report.weekly.infra_usd - feb_download_cost - storage_cost - worker_cost).abs() < 1e-8
        );
        assert_eq!(drive.weekly.usage[&Metric::WorkerRequests], 1_400_000.0);
        assert!(
            (bundle.weekly.infra_usd + drive.weekly.infra_usd - report.weekly.infra_usd).abs()
                < 1e-8
        );
        assert_eq!(
            bundle.catalog_monthly_cents,
            catalog.bundle.offer.monthly_cents
        );
        assert_eq!(bundle.included_storage_bytes, 250_000_000_000);
        assert!(bundle.projected_over_ceiling);
        assert!(bundle.weekly.investigate);
        assert!(drive.projected_month_usd_per_active_member.is_none());
        assert_eq!(evaluation.included_storage_bytes, 5_000_000_000);
        assert!(evaluation.weekly.infra_percent_of_revenue.is_none());
    }

    #[test]
    fn forty_percent_is_inclusive_and_zero_denominators_are_unavailable() {
        assert!(Totals::new(1, Usage::new(), 4.0, 1000).investigate);
        let rounded_down = f64::from_bits(4.0_f64.to_bits() - 1);
        assert!(Totals::new(1, Usage::new(), rounded_down, 1000).investigate);
        assert!(!Totals::new(1, Usage::new(), 3.9999, 1000).investigate);
        let empty = Totals::new(0, Usage::new(), 2.0, 0);
        assert!(empty.infra_usd_per_active_member.is_none());
        assert!(empty.usage_per_active_member.is_none());
        assert!(empty.infra_percent_of_revenue.is_none());
        assert!(!empty.investigate);
    }

    #[test]
    fn incomplete_dates_and_plans_outside_the_launched_catalog_fail_closed() {
        let catalog = Catalog::from_json(SYNTHETIC_CATALOG).unwrap();
        let end = "2026-12-07".parse().unwrap();
        let window = Window::from_end(end, 7).unwrap();
        let usage = window
            .dates()
            .map(|day| (day, METRICS.map(|metric| (metric, 0.0)).into()))
            .collect();
        let unknown = cohorts(json!({
            "docs": {"active_members": 20, "revenue_cents": 100, "usage_weights": {}}
        }));
        let empty = Cohorts::new();
        assert!(build(end, &usage, &unknown, &empty, &catalog, &rates()).is_err());
        assert!(build(end, &BTreeMap::new(), &empty, &empty, &catalog, &rates()).is_err());
    }
}
