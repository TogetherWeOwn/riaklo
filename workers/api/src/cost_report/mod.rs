mod provider;
mod report;

use std::collections::{BTreeMap, BTreeSet};

use chrono::{DateTime, Datelike, Days, NaiveDate};
use serde::Deserialize;
use suite_core::billing::Catalog;
use worker::{D1Database, Env};

use self::{
    provider::Source,
    report::{Cohorts, Rates, Report, Usage, Window},
};

const DAILY_CRON: &str = "0 6 * * *";
const SYNTHETIC_CRON: &str = "* * * * *";
const SYNTHETIC_TICK: &str = "2026-12-08";
// At 06:00 UTC, this range fits within seven days of log retention.
const CAPTURE_DAYS: u64 = 6;
const SYNTHETIC_CATALOG: &str =
    include_str!("../../../../crates/core/tests/fixtures/billing-test-mode.json");

type Result<T> = std::result::Result<T, &'static str>;

fn invalid() -> &'static str {
    "Invalid or incomplete report inputs"
}

pub(crate) fn mode(env: &Env) -> String {
    env.var("COST_REPORT_MODE")
        .map(|value| value.to_string())
        .unwrap_or_default()
}

pub(crate) async fn run(
    env: &Env,
    mode: &str,
    cron: &str,
    scheduled_ms: f64,
    request_id: &str,
) -> Result<()> {
    let (source, end) = match (mode, cron) {
        ("synthetic", SYNTHETIC_CRON | DAILY_CRON) => (
            Source::Synthetic,
            SYNTHETIC_TICK.parse().map_err(|_| invalid())?,
        ),
        ("live", DAILY_CRON) => (
            Source::Live(env),
            DateTime::from_timestamp_millis(scheduled_ms as i64)
                .ok_or_else(invalid)?
                .date_naive(),
        ),
        _ => return Err("Invalid cost report schedule or mode"),
    };
    let db = env
        .d1("COST_REPORT_DB")
        .map_err(|_| "Report database binding")?;
    let week_end = end
        .checked_sub_days(Days::new(u64::from(end.weekday().num_days_from_monday())))
        .ok_or_else(invalid)?;
    let collected = capture_recent(&db, &source, Window::from_end(end, CAPTURE_DAYS)?).await;
    // A provider error for a new day can coexist with a complete prior week.
    publish(&db, env, source, week_end, request_id)
        .await
        .and(collected)
}

async fn capture_recent(db: &D1Database, source: &Source<'_>, window: Window) -> Result<()> {
    #[derive(Deserialize)]
    struct Day {
        day: NaiveDate,
    }

    let captured: BTreeSet<_> = db
        .prepare("SELECT day FROM cost_report_cloudflare_days WHERE day >= ?1 AND day < ?2")
        .bind(&[
            window.start.to_string().into(),
            window.end.to_string().into(),
        ])
        .map_err(|_| "Cloudflare daily lookup")?
        .all()
        .await
        .and_then(|result| result.results::<Day>())
        .map_err(|_| "Cloudflare daily lookup")?
        .into_iter()
        .map(|row| row.day)
        .collect();
    let mut result = Ok(());
    for day in window.dates().filter(|day| !captured.contains(day)) {
        // Keep collecting other days even if one provider read fails.
        result = result.and(capture(db, source, day).await);
    }
    result
}

async fn capture(db: &D1Database, source: &Source<'_>, day: NaiveDate) -> Result<()> {
    let day_key = day.to_string();
    let usage = serde_json::to_string(&source.cloudflare(day).await?).map_err(|_| invalid())?;
    db.prepare("INSERT INTO cost_report_cloudflare_days (day, usage_json) VALUES (?1, ?2) ON CONFLICT(day) DO NOTHING")
        .bind(&[day_key.into(), usage.into()])
        .map_err(|_| "Cloudflare daily write")?
        .run()
        .await
        .map_err(|_| "Cloudflare daily write")?;
    Ok(())
}

async fn cohorts(db: &D1Database, window: Window) -> Result<Cohorts> {
    let json = db
        .prepare(
            "SELECT cohorts_json FROM cost_report_cohorts WHERE start_day = ?1 AND end_day = ?2",
        )
        .bind(&[
            window.start.to_string().into(),
            window.end.to_string().into(),
        ])
        .map_err(|_| "Aggregate cohort read")?
        .first::<String>(Some("cohorts_json"))
        .await
        .map_err(|_| "Aggregate cohort read")?
        .ok_or("Aggregate cohorts missing")?;
    serde_json::from_str(&json).map_err(|_| "Invalid aggregate cohorts")
}

async fn combined_usage(
    db: &D1Database,
    source: &Source<'_>,
    window: Window,
) -> Result<BTreeMap<NaiveDate, Usage>> {
    #[derive(Deserialize)]
    struct DailyRow {
        day: NaiveDate,
        usage_json: String,
    }

    let rows = db
        .prepare(
            "SELECT day, usage_json FROM cost_report_cloudflare_days WHERE day >= ?1 AND day < ?2",
        )
        .bind(&[
            window.start.to_string().into(),
            window.end.to_string().into(),
        ])
        .map_err(|_| "Cloudflare usage read")?
        .all()
        .await
        .and_then(|result| result.results::<DailyRow>())
        .map_err(|_| "Cloudflare usage read")?;
    if rows.len() != window.dates().count() {
        return Err("Cloudflare usage days missing");
    }
    let mut usage = source.kofra(window).await?;
    for row in rows {
        let cloudflare = serde_json::from_str::<Usage>(&row.usage_json).map_err(|_| invalid())?;
        let day = usage.get_mut(&row.day).ok_or_else(invalid)?;
        for (metric, value) in cloudflare {
            if day.insert(metric, value).is_some() {
                return Err(invalid());
            }
        }
    }
    Ok(usage)
}

async fn publish(
    db: &D1Database,
    env: &Env,
    source: Source<'_>,
    end: NaiveDate,
    request_id: &str,
) -> Result<()> {
    let week = Window::from_end(end, 7)?;
    let month = Window::month_to_date(end)?;
    let week_key = week.start.to_string();
    if db
        .prepare("SELECT 1 AS present FROM cost_reports WHERE week_start = ?1")
        .bind(&[week_key.clone().into()])
        .map_err(|_| "Report lookup")?
        .first::<u32>(Some("present"))
        .await
        .map_err(|_| "Report lookup")?
        .is_some()
    {
        return Ok(());
    }

    let catalog = match source {
        Source::Synthetic => Catalog::from_json(SYNTHETIC_CATALOG),
        Source::Live(_) => Catalog::from_json(
            &env.var("BILLING_CATALOG_JSON")
                .map_err(|_| "Billing catalog missing")?
                .to_string(),
        ),
    }
    .map_err(|_| "Invalid billing catalog")?;
    let rates: Rates = serde_json::from_str(
        &env.var("COST_RATES")
            .map_err(|_| "Cost pricing missing")?
            .to_string(),
    )
    .map_err(|_| "Invalid cost pricing")?;
    let weekly_cohorts = cohorts(db, week).await?;
    let monthly_cohorts = cohorts(db, month).await?;
    let usage = combined_usage(
        db,
        &source,
        Window {
            start: week.start.min(month.start),
            end,
        },
    )
    .await?;
    let report = report::build(
        end,
        &usage,
        &weekly_cohorts,
        &monthly_cohorts,
        &catalog,
        &rates,
    )?;
    let app = env
        .var("APP_NAME")
        .map_err(|_| "Application name missing")?
        .to_string();
    let summary = summary(&app, &report, request_id);
    let json = serde_json::to_string(&report).map_err(|_| invalid())?;
    let inserted = db.prepare(
        "INSERT INTO cost_reports (week_start, end_day, request_id, summary, report_json) VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT(week_start) DO NOTHING RETURNING request_id",
    )
    .bind(&[week_key.into(), end.to_string().into(), request_id.into(), summary.as_str().into(), json.into()])
    .map_err(|_| "Weekly report write")?
    .first::<String>(Some("request_id"))
    .await
    .map_err(|_| "Weekly report write")?;
    if inserted.is_some() {
        worker::console_log!("{summary}");
    }
    Ok(())
}

fn summary(app: &str, report: &Report, request_id: &str) -> String {
    let weekly = &report.weekly;
    let per_member = weekly
        .infra_usd_per_active_member
        .map_or_else(|| "n/a".to_string(), |cost| format!("${cost:.2}"));
    let ratio = weekly
        .infra_percent_of_revenue
        .map_or_else(|| "n/a".to_string(), |percent| format!("{percent:.1}%"));
    let label = |plans: Vec<&str>| {
        if plans.is_empty() {
            "none".into()
        } else {
            plans.join(", ")
        }
    };
    let flagged = label(
        report
            .plans
            .iter()
            .filter(|(_, row)| row.weekly.investigate)
            .map(|(plan, _)| plan.key())
            .collect(),
    );
    let projected = label(
        report
            .plans
            .iter()
            .filter(|(_, row)| row.projected_over_ceiling)
            .map(|(plan, _)| plan.key())
            .collect(),
    );
    format!(
        "{app} weekly cost {} to {} UTC | {} active | ${:.2} infra | {per_member}/active | {ratio} of revenue | fleet investigate {} | plans to investigate {flagged} | plans projected over ceiling {projected} | request {request_id}",
        report.week_start, report.through_exclusive, weekly.active_members, weekly.infra_usd, weekly.investigate
    )
}
