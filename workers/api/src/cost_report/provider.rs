use std::collections::BTreeMap;

use chrono::NaiveDate;
use serde::{de::DeserializeOwned, Deserialize};
use serde_json::{json, Value};
use worker::{Env, Fetch, Headers, Method, Request, RequestInit, RequestRedirect, Url};

use super::{
    report::{valid_value, Metric, Usage, Window, METRICS},
    Result,
};

const CLOUDFLARE_SQL: &str = "https://api.cloudflare.com/client/v4/analytics/sql";
const KOFRA_DAYS: &str = "https://api.kofra.app/v1/usage/days";
const SYNTHETIC_CF: &str = include_str!("../../cost-report/synthetic-cloudflare.json");

#[derive(Deserialize)]
struct SqlRows {
    data: Vec<Usage>,
}

fn cloudflare_usage(rows: SqlRows) -> Result<Usage> {
    let [usage] = rows.data.as_slice() else {
        return Err("Cloudflare usage row count");
    };
    let expected = METRICS
        .into_iter()
        .filter(|metric| !matches!(metric, Metric::StoredGb | Metric::DownloadedGb));
    for metric in expected {
        valid_value(*usage.get(&metric).ok_or("Cloudflare metric missing")?)?;
    }
    if usage.len() != METRICS.len() - 2 {
        return Err("Unexpected Cloudflare metric");
    }
    Ok(usage.clone())
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum UsageStatus {
    Provisional,
    Final,
    UnderReview,
}

#[derive(Deserialize)]
struct KofraDay {
    day: NaiveDate,
    status: UsageStatus,
    peak_stored_bytes: u64,
    downloaded_bytes: u64,
}

#[derive(Deserialize)]
struct KofraDays {
    data: Vec<KofraDay>,
    next_cursor: Option<String>,
}

fn kofra_usage(rows: KofraDays, window: Window) -> Result<BTreeMap<NaiveDate, Usage>> {
    let mut usage = BTreeMap::new();
    for row in rows
        .data
        .into_iter()
        .filter(|row| row.day >= window.start && row.day < window.end)
    {
        if matches!(row.status, UsageStatus::UnderReview)
            || usage
                .insert(
                    row.day,
                    [
                        (Metric::StoredGb, row.peak_stored_bytes as f64 / 1e9),
                        (Metric::DownloadedGb, row.downloaded_bytes as f64 / 1e9),
                    ]
                    .into(),
                )
                .is_some()
        {
            return Err("Kofra usage day under review or repeated");
        }
    }
    if usage.len() != window.dates().count() || rows.next_cursor.is_some() {
        return Err("Kofra usage range incomplete");
    }
    Ok(usage)
}

pub(super) enum Source<'a> {
    Synthetic,
    Live(&'a Env),
}

impl Source<'_> {
    pub async fn cloudflare(&self, day: NaiveDate) -> Result<Usage> {
        let Self::Live(env) = self else {
            return cloudflare_usage(
                serde_json::from_str(SYNTHETIC_CF).map_err(|_| "Cloudflare fixture")?,
            );
        };

        // Dataset availability and script/database/namespace scope are account
        // specific. Each configured SELECT is aggregate-only and read-only.
        let queries: Vec<String> = serde_json::from_str(
            &env.var("COST_CF_QUERIES")
                .map_err(|_| "Cloudflare queries missing")?
                .to_string(),
        )
        .map_err(|_| "Invalid Cloudflare queries")?;
        if queries.is_empty() || queries.len() > 5 {
            return Err("Invalid Cloudflare query count");
        }
        let account = env
            .var("COST_CF_ACCOUNT")
            .map_err(|_| "Cloudflare account missing")?
            .to_string();
        let token = env
            .secret("COST_CF_READ_TOKEN")
            .map_err(|_| "Cloudflare read token missing")?
            .to_string();
        let tomorrow = day.succ_opt().ok_or("Invalid usage day")?;
        let mut usage = Usage::new();
        for query in queries {
            let SqlRows { data } = request(
                CLOUDFLARE_SQL,
                &token,
                Some(json!({
                    "query": query,
                    "params": {
                        "account": account,
                        "start": format!("{day}T00:00:00Z"),
                        "end": format!("{tomorrow}T00:00:00Z")
                    }
                })),
            )
            .await
            .map_err(|_| "Cloudflare analytics request")?;
            let [row] = data.as_slice() else {
                return Err("Cloudflare usage row count");
            };
            for (&metric, &value) in row {
                if usage.insert(metric, value).is_some() {
                    return Err("Repeated Cloudflare metric");
                }
            }
        }
        cloudflare_usage(SqlRows { data: vec![usage] })
    }

    pub async fn kofra(&self, window: Window) -> Result<BTreeMap<NaiveDate, Usage>> {
        let Self::Live(env) = self else {
            let rows = KofraDays {
                data: window
                    .dates()
                    .map(|day| KofraDay {
                        day,
                        status: UsageStatus::Final,
                        peak_stored_bytes: 38_000_000_000_000,
                        downloaded_bytes: 9_000_000_000_000,
                    })
                    .collect(),
                next_cursor: None,
            };
            return kofra_usage(rows, window);
        };

        let after = window.start.pred_opt().ok_or("Invalid usage range")?;
        let mut url = Url::parse(KOFRA_DAYS).map_err(|_| "Invalid Kofra endpoint")?;
        url.query_pairs_mut()
            .append_pair("after", &after.to_string())
            .append_pair("limit", "100");
        let token = env
            .secret("COST_KOFRA_READ_TOKEN")
            .map_err(|_| "Kofra read token missing")?
            .to_string();
        let rows = request(url.as_str(), &token, None)
            .await
            .map_err(|_| "Kofra usage request")?;
        kofra_usage(rows, window)
    }
}

async fn request<T: DeserializeOwned>(
    url: &str,
    token: &str,
    body: Option<Value>,
) -> worker::Result<T> {
    let headers = Headers::new();
    headers.set("Authorization", &format!("Bearer {token}"))?;
    let mut init = RequestInit::new();
    init.with_redirect(RequestRedirect::Error);
    if let Some(body) = body {
        headers.set("Content-Type", "application/json")?;
        init.with_method(Method::Post)
            .with_body(Some(body.to_string().into()));
    }
    init.with_headers(headers);
    let mut response = Fetch::Request(Request::new_with_init(url, &init)?)
        .send()
        .await?;
    if response.status_code() != 200 {
        return Err(worker::Error::RustError(
            "Provider returned an error status".into(),
        ));
    }
    response.json().await
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn cloudflare_usage_requires_every_meter_and_one_aggregate_row() {
        let fixture: Value = serde_json::from_str(SYNTHETIC_CF).unwrap();
        assert_eq!(
            cloudflare_usage(serde_json::from_value(fixture.clone()).unwrap()).unwrap()
                [&Metric::WorkerCpuMs],
            8_000_000.0
        );
        let mut missing = fixture.clone();
        missing["data"][0]
            .as_object_mut()
            .unwrap()
            .remove("logs_gb");
        assert!(cloudflare_usage(serde_json::from_value(missing).unwrap()).is_err());
        let mut negative = fixture;
        negative["data"][0]["kv_lists"] = json!(-10);
        assert!(cloudflare_usage(serde_json::from_value(negative).unwrap()).is_err());
    }

    #[test]
    fn kofra_usage_uses_only_complete_expected_days() {
        let window = Window::from_end("2026-12-03".parse().unwrap(), 1).unwrap();
        let row = json!({
            "day": "2026-12-02", "status": "provisional",
            "peak_stored_bytes": 4_500_000_000u64, "downloaded_bytes": 500_000_000,
            "uploaded_bytes": 0, "requests_approx": 0
        });
        let parse =
            |rows| serde_json::from_value(json!({"data": rows, "next_cursor": null})).unwrap();
        let usage = kofra_usage(parse(vec![row.clone()]), window).unwrap();
        assert_eq!(usage[&window.start][&Metric::StoredGb], 4.5);
        assert_eq!(usage[&window.start][&Metric::DownloadedGb], 0.5);
        assert!(kofra_usage(parse(vec![row.clone(), row.clone()]), window).is_err());
        let mut disputed = row;
        disputed["status"] = json!("under_review");
        assert!(kofra_usage(parse(vec![disputed]), window).is_err());
        assert!(kofra_usage(parse(vec![]), window).is_err());
    }
}
