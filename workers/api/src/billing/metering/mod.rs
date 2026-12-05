mod store;

use js_sys::Date;
use p256::elliptic_curve::subtle::ConstantTimeEq;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::json;
use suite_core::billing::{
    Access, AccountId, BillingPeriod, Catalog, Entitlements, StorageEvent, StorageMeter,
};
use worker::{wasm_bindgen::JsValue, Method, Request, Response, Result};

use super::{auth, entitlements::View, now, store::EntitlementRow, unavailable, Billing};
use store::{Consent, Ledger, Snapshot};

const MAX_EXTRA_GB: u64 = 10_000;
const MAX_EXACT_INTEGER: u64 = (1 << 53) - 1;
const MAX_SNAPSHOTS: u32 = 4096;
const QUOTE_TTL: u64 = 300;

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Route {
    Status,
    Quote,
    Activate,
    Snapshot,
}

impl Route {
    pub(super) fn match_request(method: Method, path: &str) -> Option<Self> {
        match (method, path) {
            (Method::Get, "/billing/v1/storage") => Some(Self::Status),
            (Method::Post, "/billing/v1/storage/quote") => Some(Self::Quote),
            (Method::Post, "/billing/v1/storage/activate") => Some(Self::Activate),
            (Method::Post, "/billing/v1/storage/snapshots") => Some(Self::Snapshot),
            _ => None,
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct QuoteInput {
    extra_storage_gb: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ActivateInput {
    quote_id: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SnapshotInput {
    subject: String,
    id: String,
    at: u64,
    sequence: u32,
    total_bytes: u64,
}

#[derive(Serialize)]
pub(super) struct Status {
    period_start: u64,
    period_end: u64,
    included_storage_bytes: u64,
    storage_limit_bytes: u64,
    retained_bytes: Option<u64>,
    extra_storage_gb: Option<u64>,
    accepted_at: Option<u64>,
    projected_charge_cents: Option<u64>,
    suspended: bool,
    monthly_spend_cap_cents: Option<u64>,
    cap_notice_percent: Option<u8>,
    uploads_paused: Option<bool>,
    can_quote: bool,
}

pub(crate) enum Change {
    Quote(u64),
    Activate(String),
}

#[derive(Serialize)]
#[serde(untagged)]
pub(super) enum Changed {
    Quote(Quote),
    Activated {
        accepted_at: u64,
        period_end: u64,
        extra_storage_gb: u64,
    },
}

#[derive(Serialize)]
pub(super) struct Quote {
    quote_id: String,
    expires_at: u64,
    period_start: u64,
    period_end: u64,
    projection_starts_at: u64,
    included_storage_bytes: u64,
    retained_bytes: u64,
    extra_storage_gb: u64,
    storage_limit_bytes: u64,
    rate_microusd_per_gb_month: u64,
    currency: &'static str,
    projected_overage_byte_seconds: String,
    gb_month_byte_seconds: String,
    projected_charge_cents: u64,
    monthly_spend_cap_cents: u64,
}

pub(crate) enum Rejection {
    StaleQuote,
    PaidPlanRequired,
    PaymentOverdue,
    AlreadyAccepted,
    InvalidCap,
    UsageUnavailable,
}

impl Rejection {
    pub(crate) fn details(&self) -> (&'static str, &'static str, u16) {
        match self {
            Self::StaleQuote => (
                "storage_quote_stale",
                "Get a new estimate and review it before confirming.",
                409,
            ),
            Self::PaidPlanRequired => (
                "paid_plan_required",
                "Choose a paid plan before adding metered storage.",
                409,
            ),
            Self::PaymentOverdue => (
                "payment_overdue",
                "Update your payment method before changing metered storage.",
                409,
            ),
            Self::AlreadyAccepted => (
                "storage_already_accepted",
                "You already confirmed a storage cap for this month.",
                409,
            ),
            Self::InvalidCap => (
                "invalid_storage_cap",
                "Enter a whole number from 1 to 10,000 GB.",
                400,
            ),
            Self::UsageUnavailable => (
                "storage_usage_unavailable",
                "Storage usage is updating. Try again shortly.",
                409,
            ),
        }
    }
}

impl Billing<'_> {
    pub(super) fn metering_enabled(&self) -> bool {
        self.env
            .var("BILLING_METERING_TEST_ENABLED")
            .is_ok_and(|value| value.to_string() == "true")
    }

    pub(super) async fn publish_storage_snapshot(&self, req: &mut Request) -> Result<Response> {
        let secret = self
            .env
            .secret("BILLING_METERING_WRITER_SECRET")?
            .to_string();
        if !token_shape(&secret) {
            return Err(unavailable());
        }
        let supplied = req.headers().get("authorization")?;
        let matches = supplied
            .as_deref()
            .and_then(|header| header.split_once(' '))
            .is_some_and(|(scheme, token)| {
                scheme.eq_ignore_ascii_case("Bearer")
                    && bool::from(token.as_bytes().ct_eq(secret.as_bytes()))
            });
        if !matches {
            return self.error("invalid_writer_token", 401);
        }
        if !self
            .env
            .rate_limiter("AUTH_RATE")?
            .limit("billing:storage-writer".into())
            .await?
            .success
        {
            return self.error("rate_limited", 429);
        }
        let Some(input) = read_json::<SnapshotInput>(req).await? else {
            return self.error("invalid_snapshot", 400);
        };
        let current = now();
        let period = current_month(current)?;
        if !token_shape(&input.subject)
            || !(1..=64).contains(&input.id.len())
            || !input
                .id
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b"-_".contains(&byte))
            || !(period.start()..=current).contains(&input.at)
            || input.sequence >= MAX_SNAPSHOTS
            || (input.sequence == 0 && input.at != period.start())
            || input.total_bytes > MAX_EXACT_INTEGER
        {
            return self.error("invalid_snapshot", 400);
        }
        if !Ledger(&self.db.0).record(period, &input).await? {
            return self.error("conflicting_snapshot", 409);
        }
        Response::from_json(&json!({"recorded": true}))
    }

    pub(super) async fn storage(
        &self,
        route: Route,
        req: &mut Request,
        sub: &str,
        catalog: &Catalog,
        rows: &[EntitlementRow],
        view: &View<'_>,
    ) -> Result<Response> {
        if route == Route::Status {
            return Response::from_json(&self.storage_status(sub, catalog, rows, view).await?);
        }
        let change = if route == Route::Activate {
            let Some(input) = read_json::<ActivateInput>(req).await? else {
                return self.error("invalid_activation", 400);
            };
            Change::Activate(input.quote_id)
        } else {
            let Some(input) = read_json::<QuoteInput>(req).await? else {
                return self.error("invalid_storage_cap", 400);
            };
            Change::Quote(input.extra_storage_gb)
        };
        match self
            .change_storage(change, sub, catalog, rows, view)
            .await?
        {
            Ok(changed) => Response::from_json(&changed),
            Err(rejection) => {
                let (code, _, status) = rejection.details();
                self.error(code, status)
            }
        }
    }

    pub(super) async fn change_storage(
        &self,
        change: Change,
        sub: &str,
        catalog: &Catalog,
        rows: &[EntitlementRow],
        view: &View<'_>,
    ) -> Result<std::result::Result<Changed, Rejection>> {
        if restricted(view) {
            return Ok(Err(Rejection::PaymentOverdue));
        }
        let ledger = Ledger(&self.db.0);
        let current = now();
        let period = current_month(current)?;
        let plans = plan_stamp(rows)?;
        let entitlements = Entitlements {
            included_storage_bytes: view.included_storage_bytes,
            ..Entitlements::default()
        };
        let consent = ledger.consent(sub, period).await?;
        let included = entitlements.included_storage_bytes;
        let rate = catalog.payg_microusd_per_gb_month;
        let cap = match change {
            Change::Quote(cap) => cap,
            Change::Activate(quote_id) => {
                if let Some(record) = consent.filter(|record| {
                    record.quote_id == quote_id && record.matches(&plans, included, rate)
                }) {
                    if let Some(accepted_at) = ledger
                        .activate(sub, period, &record, &self.issuer, now())
                        .await?
                    {
                        return Ok(Ok(Changed::Activated {
                            accepted_at,
                            period_end: period.end(),
                            extra_storage_gb: record.extra_gb,
                        }));
                    }
                }
                return Ok(Err(Rejection::StaleQuote));
            }
        };
        if view.active_plans.is_empty() || view.apps.is_empty() {
            return Ok(Err(Rejection::PaidPlanRequired));
        }
        if consent.is_some_and(|record| record.accepted_at.is_some()) {
            return Ok(Err(Rejection::AlreadyAccepted));
        }
        if !(1..=MAX_EXTRA_GB).contains(&cap) {
            return Ok(Err(Rejection::InvalidCap));
        }
        let terms = catalog
            .storage_terms(&entitlements, Some(cap))
            .map_err(|_| unavailable())?;
        if !(1..=MAX_EXACT_INTEGER).contains(&rate)
            || terms.storage_limit_bytes() > MAX_EXACT_INTEGER
        {
            return Err(unavailable());
        }
        let snapshots = ledger.snapshots(sub, period).await?;
        let Some(meter) = storage_meter(view.account_id, period, &snapshots)? else {
            return Ok(Err(Rejection::UsageUnavailable));
        };
        let usage = meter
            .quote_from(terms, current)
            .map_err(|_| unavailable())?;
        let quote = Consent {
            quote_id: auth::random_token()?,
            quote_expires_at: period.end().min(current + QUOTE_TTL),
            plans,
            snapshot_count: snapshots.len() as u32,
            included_bytes: included,
            extra_gb: cap,
            rate_microusd: rate,
            accepted_at: None,
        };
        if !ledger
            .save_quote(sub, period, &quote, current, usage.charge_cents)
            .await?
        {
            return Ok(Err(Rejection::AlreadyAccepted));
        }
        Ok(Ok(Changed::Quote(Quote {
            quote_id: quote.quote_id,
            expires_at: quote.quote_expires_at,
            period_start: period.start(),
            period_end: period.end(),
            projection_starts_at: current,
            included_storage_bytes: included,
            retained_bytes: snapshots.last().ok_or_else(unavailable)?.total_bytes,
            extra_storage_gb: cap,
            storage_limit_bytes: terms.storage_limit_bytes(),
            rate_microusd_per_gb_month: rate,
            currency: "usd",
            projected_overage_byte_seconds: usage.overage_byte_seconds.to_string(),
            gb_month_byte_seconds: period.gb_month_byte_seconds().to_string(),
            projected_charge_cents: usage.charge_cents,
            monthly_spend_cap_cents: monthly_spend_cap(cap, rate)?,
        })))
    }

    pub(super) async fn storage_status(
        &self,
        sub: &str,
        catalog: &Catalog,
        rows: &[EntitlementRow],
        view: &View<'_>,
    ) -> Result<Status> {
        let ledger = Ledger(&self.db.0);
        let period = current_month(now())?;
        let plans = plan_stamp(rows)?;
        let included = view.included_storage_bytes;
        let entitlements = Entitlements {
            included_storage_bytes: included,
            ..Entitlements::default()
        };
        let accepted = ledger
            .consent(sub, period)
            .await?
            .filter(|record| record.accepted_at.is_some());
        let active = accepted
            .as_ref()
            .filter(|record| record.matches(&plans, included, catalog.payg_microusd_per_gb_month));
        let cap = active.map(|record| record.extra_gb);
        let terms = catalog
            .storage_terms(&entitlements, cap)
            .map_err(|_| unavailable())?;
        let accepted_at = active.and_then(|record| record.accepted_at);
        let (retained_bytes, projected_charge_cents) = if let Some(at) = accepted_at {
            let snapshots = ledger.snapshots(sub, period).await?;
            let charge = storage_meter(view.account_id, period, &snapshots)?
                .map(|meter| meter.quote_from(terms, at).map(|quote| quote.charge_cents))
                .transpose()
                .map_err(|_| unavailable())?;
            (
                snapshots.last().map(|snapshot| snapshot.total_bytes),
                charge,
            )
        } else {
            (ledger.retained_bytes(sub, period).await?, None)
        };
        // Read-only and suspended accounts cannot grow: the limit apps check is the
        // bytes already retained.
        let limit = if restricted(view) {
            terms.storage_limit_bytes().min(retained_bytes.unwrap_or(0))
        } else {
            terms.storage_limit_bytes()
        };
        Ok(Status {
            period_start: period.start(),
            period_end: period.end(),
            included_storage_bytes: included,
            storage_limit_bytes: limit,
            retained_bytes,
            extra_storage_gb: cap,
            accepted_at,
            projected_charge_cents,
            suspended: accepted.is_some() && active.is_none(),
            monthly_spend_cap_cents: active
                .map(|record| monthly_spend_cap(record.extra_gb, record.rate_microusd))
                .transpose()?,
            cap_notice_percent: retained_bytes
                .zip(cap)
                .and_then(|(retained, _)| cap_notice(retained, included, limit)),
            uploads_paused: if limit == 0 || restricted(view) {
                Some(true)
            } else {
                retained_bytes.map(|retained| retained >= limit)
            },
            can_quote: accepted.is_none()
                && !restricted(view)
                && !view.apps.is_empty()
                && !view.active_plans.is_empty()
                && retained_bytes.is_some(),
        })
    }
}

/// A failed renewal has taken write access away. Exports stay available.
fn restricted(view: &View<'_>) -> bool {
    matches!(view.access, Some(Access::ReadOnly | Access::Suspended))
}

fn monthly_spend_cap(extra_gb: u64, rate_microusd: u64) -> Result<u64> {
    let micros = u128::from(extra_gb) * u128::from(rate_microusd);
    u64::try_from((micros + 5_000) / 10_000).map_err(|_| unavailable())
}

fn cap_notice(retained: u64, included: u64, limit: u64) -> Option<u8> {
    // At a fixed rate, the share of extra capacity is also the share of the monthly spend cap.
    if retained >= limit {
        Some(100)
    } else if u128::from(retained.saturating_sub(included)) * 100
        >= u128::from(limit - included) * 80
    {
        Some(80)
    } else {
        None
    }
}

impl Consent {
    fn matches(&self, plans: &str, included: u64, rate: u64) -> bool {
        self.plans == plans && self.included_bytes == included && self.rate_microusd == rate
    }
}

fn plan_stamp(rows: &[EntitlementRow]) -> Result<String> {
    let mut plans: Vec<_> = rows
        .iter()
        .filter_map(|row| row.active_plan.map(|plan| (row.checkout.id.as_str(), plan)))
        .collect();
    plans.sort_unstable_by_key(|&(id, _)| id);
    Ok(serde_json::to_string(&plans)?)
}

fn storage_meter(
    account: &str,
    period: BillingPeriod,
    snapshots: &[Snapshot],
) -> Result<Option<StorageMeter>> {
    let Some(opening) = snapshots.first() else {
        return Ok(None);
    };
    if opening.captured_at != period.start() || opening.sequence != 0 {
        return Ok(None);
    }
    let mut meter = StorageMeter::new(AccountId::new(account), period, opening.total_bytes);
    let mut previous = opening;
    for snapshot in &snapshots[1..] {
        if snapshot.sequence != previous.sequence + 1 || snapshot.captured_at < previous.captured_at
        {
            return Ok(None);
        }
        meter
            .record(StorageEvent {
                id: snapshot.id.clone(),
                at: snapshot.captured_at,
                sequence: snapshot.sequence.into(),
                total_bytes: snapshot.total_bytes,
            })
            .map_err(|_| unavailable())?;
        previous = snapshot;
    }
    Ok(Some(meter))
}

fn current_month(now: u64) -> Result<BillingPeriod> {
    let date = Date::new(&JsValue::from_f64(now as f64 * 1000.0));
    let year = f64::from(date.get_utc_full_year());
    let month = f64::from(date.get_utc_month());
    BillingPeriod::new(
        (Date::utc(year, month) / 1000.0) as u64,
        (Date::utc(year, month + 1.0) / 1000.0) as u64,
    )
    .map_err(|_| unavailable())
}

fn token_shape(value: &str) -> bool {
    value.len() == 43
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_".contains(&byte))
}

async fn read_json<T: DeserializeOwned>(req: &mut Request) -> Result<Option<T>> {
    Ok(auth::read_body(req, "application/json", 1024)
        .await?
        .and_then(|body| serde_json::from_str(&body).ok()))
}
