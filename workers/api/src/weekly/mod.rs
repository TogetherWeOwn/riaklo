//! The no-PII weekly record. Dormant unless `WEEKLY_RECORD_ENABLED` is `true`.
//!
//! Counters live in `ACCOUNTS_DB` as aggregate rows. Nothing here stores a
//! member, session, file or request identifier. Recording never changes a
//! response: every failure is swallowed.

use serde::Deserialize;
use sha2::{Digest, Sha256};
use suite_core::weekly::{readout, Count, Metric, Week};
use worker::{
    console_log, wasm_bindgen::JsValue, Context, D1Database, D1PreparedStatement, Date, Env,
    Method, Request, Response, Result,
};

use crate::auth;

const EVENTS: &str = "/weekly/v1/events";
const READOUT: &str = "/weekly/v1/readout";
const MIN_TOKEN: usize = 32;
const ONCE_RETENTION_SECONDS: i64 = 14 * 86_400;

pub(crate) const ROUTES: [&str; 2] = [EVENTS, READOUT];

pub(crate) fn enabled(env: &Env) -> bool {
    env.var("WEEKLY_RECORD_ENABLED")
        .is_ok_and(|value| value.to_string() == "true")
}

pub(crate) fn readout_cron(env: &Env, cron: &str) -> bool {
    enabled(env)
        && env
            .var("WEEKLY_READOUT_CRON")
            .is_ok_and(|value| !cron.is_empty() && value.to_string() == cron)
}

fn now_seconds() -> i64 {
    (Date::now().as_millis() / 1000) as i64
}

fn statement(db: &D1Database, sql: &str, values: &[JsValue]) -> Result<D1PreparedStatement> {
    db.prepare(sql).bind(values)
}

/// The metric a response status feeds, if any. Not-found and rate-limited
/// responses are scanner noise. Unlisted routes only count server errors. The
/// weekly routes never count themselves.
pub(crate) fn error_metric(status: u16, route: &str) -> Option<Metric> {
    if ROUTES.contains(&route) {
        return None;
    }
    match status {
        500..=599 => Some(Metric::ErrorServer),
        404 | 429 => None,
        400..=499 if route != "/:other" => Some(Metric::ErrorClient),
        _ => None,
    }
}

/// A handle to the counters, or nothing while the record is off.
pub(crate) struct Recorder(D1Database);

impl Recorder {
    pub(crate) fn new(env: &Env) -> Option<Self> {
        if !enabled(env) {
            return None;
        }
        env.d1("ACCOUNTS_DB").ok().map(Self)
    }

    pub(crate) async fn add(&self, metric: Metric, dimension: &str) -> Result<()> {
        if !metric.valid_dimension(dimension) {
            return Err(worker::Error::RustError("invalid counter".into()));
        }
        statement(
            &self.0,
            include_str!("sql/increment.sql"),
            &[
                Week::containing(now_seconds()).key().into(),
                metric.key().into(),
                dimension.into(),
            ],
        )?
        .run()
        .await?;
        Ok(())
    }

    /// Count an event once, however often the caller retries. `event` is an
    /// opaque identifier that is stored only as a SHA-256 digest.
    pub(crate) async fn add_once(
        &self,
        metric: Metric,
        dimension: &str,
        event: &str,
    ) -> Result<()> {
        if !metric.valid_dimension(dimension) {
            return Err(worker::Error::RustError("invalid counter".into()));
        }
        let key = hex::encode(Sha256::digest(format!("{}:{event}", metric.key())));
        statement(
            &self.0,
            include_str!("sql/once.sql"),
            &[
                key.into(),
                Week::containing(now_seconds()).key().into(),
                metric.key().into(),
                dimension.into(),
            ],
        )?
        .run()
        .await?;
        Ok(())
    }

    /// Record after the response is on its way.
    pub(crate) fn spawn(self, ctx: &Context, metric: Metric, dimension: String) {
        ctx.wait_until(async move {
            let _ = self.add(metric, &dimension).await;
        });
    }
}

#[derive(Deserialize)]
struct Stored {
    metric: String,
    dimension: String,
    count: u64,
}

async fn counts(db: &D1Database, week: Week) -> Result<Vec<Count>> {
    let rows = statement(db, include_str!("sql/read.sql"), &[week.key().into()])?
        .all()
        .await?
        .results::<Stored>()?;
    // The table's CHECK keeps stored metrics inside the closed list.
    Ok(rows
        .into_iter()
        .filter_map(|row| {
            Some(Count {
                metric: Metric::parse(&row.metric)?,
                dimension: row.dimension,
                count: row.count,
            })
        })
        .collect())
}

fn app_name(env: &Env) -> String {
    env.var("APP_NAME")
        .map(|value| value.to_string())
        .unwrap_or_default()
}

/// Freeze the previous week's text once. A rerun, including a retried
/// scheduled invocation, leaves the first readout untouched.
pub(crate) async fn run_readout(env: &Env, now: i64) -> Result<()> {
    let db = env.d1("ACCOUNTS_DB")?;
    let week = Week::containing(now).previous();
    let key = week.key();
    let existing = statement(
        &db,
        include_str!("sql/read_readout.sql"),
        &[key.as_str().into()],
    )?
    .first::<String>(Some("body"))
    .await?;
    if existing.is_none() {
        // Sign-ups come from the accounts table at close, so a hook cannot miss one.
        // A deployment without that table still records the other counters.
        let _ = statement(
            &db,
            include_str!("sql/signups.sql"),
            &[
                key.as_str().into(),
                (week.start() as f64).into(),
                (week.end() as f64).into(),
            ],
        )?
        .run()
        .await;
        let body = readout(&app_name(env), week, &counts(&db, week).await?);
        statement(
            &db,
            include_str!("sql/store_readout.sql"),
            &[
                key.as_str().into(),
                body.as_str().into(),
                (now as f64).into(),
            ],
        )?
        .run()
        .await?;
        console_log!("{body}");
    }
    let cutoff = Week::containing(now - ONCE_RETENTION_SECONDS).key();
    statement(&db, include_str!("sql/prune.sql"), &[cutoff.into()])?
        .run()
        .await?;
    Ok(())
}

fn failure(code: &str, status: u16, request_id: &str) -> Result<Response> {
    Ok(Response::from_json(&serde_json::json!({
        "error": code, "request_id": request_id
    }))?
    .with_status(status))
}

fn same(left: &str, right: &str) -> bool {
    let (left, right) = (Sha256::digest(left), Sha256::digest(right));
    left.iter()
        .zip(right.iter())
        .fold(0, |difference, (a, b)| difference | (a ^ b))
        == 0
}

/// `Ok(false)` is a rejected caller. A missing or short secret is a
/// configuration error, so the caller sees 503 rather than an open route.
fn authorized(req: &Request, env: &Env, secret: &str) -> Result<bool> {
    let expected = env.secret(secret)?.to_string();
    if expected.len() < MIN_TOKEN {
        return Err(worker::Error::RustError("weekly token".into()));
    }
    Ok(req
        .headers()
        .get("authorization")?
        .as_deref()
        .and_then(|value| value.strip_prefix("Bearer "))
        .is_some_and(|token| same(token, &expected)))
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Event {
    metric: String,
    #[serde(default)]
    dimension: String,
}

pub(super) async fn serve(mut req: Request, env: &Env, request_id: &str) -> Result<Response> {
    let result = async {
        if !enabled(env) {
            return failure("not_found", 404, request_id);
        }
        match (req.method(), req.path().as_str()) {
            (Method::Post, EVENTS) => {
                if !authorized(&req, env, "WEEKLY_INGEST_TOKEN")? {
                    return failure("unauthorized", 401, request_id);
                }
                let Some(body) = auth::read_body(&mut req, "application/json", 512).await? else {
                    return failure("invalid_event", 400, request_id);
                };
                let Some((metric, dimension)) = serde_json::from_str::<Event>(&body)
                    .ok()
                    .and_then(|event| Some((Metric::parse(&event.metric)?, event.dimension)))
                    .filter(|(metric, dimension)| {
                        metric.ingestable() && metric.valid_dimension(dimension)
                    })
                else {
                    return failure("invalid_event", 400, request_id);
                };
                let Some(recorder) = Recorder::new(env) else {
                    return failure("weekly_unavailable", 503, request_id);
                };
                recorder.add(metric, &dimension).await?;
                Ok(Response::empty()?.with_status(204))
            }
            (Method::Get, READOUT) => {
                if !authorized(&req, env, "WEEKLY_READOUT_TOKEN")? {
                    return failure("unauthorized", 401, request_id);
                }
                let url = req.url()?;
                let week = match url.query_pairs().find(|(name, _)| name == "week") {
                    Some((_, value)) => match Week::parse(&value) {
                        Some(week) => week,
                        None => return failure("invalid_week", 400, request_id),
                    },
                    None => Week::containing(now_seconds()).previous(),
                };
                let db = env.d1("ACCOUNTS_DB")?;
                let stored = statement(
                    &db,
                    include_str!("sql/read_readout.sql"),
                    &[week.key().into()],
                )?
                .first::<String>(Some("body"))
                .await?;
                // Without a frozen readout, show the counters so far.
                let body = match stored {
                    Some(body) => body,
                    None => readout(&app_name(env), week, &counts(&db, week).await?),
                };
                let mut response = Response::ok(body)?;
                response
                    .headers_mut()
                    .set("Content-Type", "text/plain; charset=utf-8")?;
                Ok(response)
            }
            _ => failure("not_found", 404, request_id),
        }
    }
    .await;
    result.or_else(|_| failure("weekly_unavailable", 503, request_id))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn errors_count_by_status_and_route() {
        assert_eq!(error_metric(500, "/signin"), Some(Metric::ErrorServer));
        assert_eq!(error_metric(503, "/:other"), Some(Metric::ErrorServer));
        assert_eq!(error_metric(400, "/signin"), Some(Metric::ErrorClient));
        assert_eq!(
            error_metric(403, "/account/plan"),
            Some(Metric::ErrorClient)
        );
        for (status, route) in [
            (404, "/signin"),
            (429, "/signin"),
            (400, "/:other"),
            (401, "/weekly/v1/events"),
            (500, "/weekly/v1/readout"),
            (200, "/signin"),
            (302, "/signin"),
        ] {
            assert_eq!(error_metric(status, route), None, "{status} {route}");
        }
    }

    #[test]
    fn tokens_compare_exactly() {
        assert!(same("a".repeat(40).as_str(), &"a".repeat(40)));
        assert!(!same("a".repeat(40).as_str(), &"a".repeat(39)));
        assert!(!same("", "a"));
    }

    #[test]
    fn every_weekly_route_has_an_error_label() {
        for route in ROUTES {
            assert!(route.starts_with("/weekly/v1/"));
        }
    }
}
