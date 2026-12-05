//! The no-PII weekly record: a closed set of aggregate counters, UTC week
//! windows and a deterministic, no-AI readout.
//!
//! Counters hold only a week, a metric, a short dimension and a count. No
//! member, session, file or request identifier ever reaches this module.

use std::collections::BTreeMap;
use std::fmt::Write;

/// The Drive beta gate for transfer completion: at least 99% over at least
/// 200 attempted, non-cancelled transfers.
pub const TRANSFER_GATE_MIN_ATTEMPTS: u64 = 200;
pub const TRANSFER_GATE_MIN_TENTHS: u64 = 990;

/// Support resolution age in clock hours from receipt: up to 4, over 4 to 24,
/// over 24 to 72, and over 72. Order is the report order.
pub const RESPONSE_BUCKETS: [&str; 4] = ["le4h", "le24h", "le72h", "gt72h"];

const SECONDS_PER_DAY: i64 = 86_400;

/// Every counter the record knows. Anything else is rejected at the edge.
#[derive(Clone, Copy, Debug, Eq, Hash, Ord, PartialEq, PartialOrd)]
pub enum Metric {
    AccountCreated,
    FirstUpload,
    SigninSucceeded,
    SigninFailed,
    TransferSucceeded,
    TransferFailed,
    ErrorClient,
    ErrorServer,
    UpgradeStarted,
    UpgradeCompleted,
    SupportReceived,
    SupportResolved,
}

impl Metric {
    pub const ALL: [Self; 12] = [
        Self::AccountCreated,
        Self::FirstUpload,
        Self::SigninSucceeded,
        Self::SigninFailed,
        Self::TransferSucceeded,
        Self::TransferFailed,
        Self::ErrorClient,
        Self::ErrorServer,
        Self::UpgradeStarted,
        Self::UpgradeCompleted,
        Self::SupportReceived,
        Self::SupportResolved,
    ];

    /// Counters an app or sibling Worker may report over the ingest API.
    pub const INGESTABLE: [Self; 5] = [
        Self::FirstUpload,
        Self::TransferSucceeded,
        Self::TransferFailed,
        Self::SupportReceived,
        Self::SupportResolved,
    ];

    pub fn key(self) -> &'static str {
        match self {
            Self::AccountCreated => "account_created",
            Self::FirstUpload => "first_upload",
            Self::SigninSucceeded => "signin_succeeded",
            Self::SigninFailed => "signin_failed",
            Self::TransferSucceeded => "transfer_succeeded",
            Self::TransferFailed => "transfer_failed",
            Self::ErrorClient => "error_client",
            Self::ErrorServer => "error_server",
            Self::UpgradeStarted => "upgrade_started",
            Self::UpgradeCompleted => "upgrade_completed",
            Self::SupportReceived => "support_received",
            Self::SupportResolved => "support_resolved",
        }
    }

    pub fn parse(key: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|metric| metric.key() == key)
    }

    pub fn ingestable(self) -> bool {
        Self::INGESTABLE.contains(&self)
    }

    /// Error counters carry a route from the caller's allowlist, support
    /// resolutions carry an age bucket and every other counter has no dimension.
    pub fn valid_dimension(self, dimension: &str) -> bool {
        match self {
            Self::SupportResolved => RESPONSE_BUCKETS.contains(&dimension),
            Self::ErrorClient | Self::ErrorServer => route_shape(dimension),
            _ => dimension.is_empty(),
        }
    }
}

fn route_shape(route: &str) -> bool {
    (1..=48).contains(&route.len())
        && route.starts_with('/')
        && route.bytes().all(
            |byte| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'/' | b':' | b'.' | b'_' | b'-'),
        )
}

/// A Monday-to-Sunday UTC week.
#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub struct Week(i64);

impl Week {
    pub fn containing(epoch_seconds: i64) -> Self {
        let day = epoch_seconds.div_euclid(SECONDS_PER_DAY);
        // 1970-01-01 was a Thursday, three days after Monday.
        Self((day - (day + 3).rem_euclid(7)) * SECONDS_PER_DAY)
    }

    pub fn previous(self) -> Self {
        Self(self.0 - 7 * SECONDS_PER_DAY)
    }

    pub fn start(self) -> i64 {
        self.0
    }

    pub fn end(self) -> i64 {
        self.0 + 7 * SECONDS_PER_DAY
    }

    pub fn key(self) -> String {
        let (year, month, day) = civil_from_days(self.0 / SECONDS_PER_DAY);
        format!("{year:04}-{month:02}-{day:02}")
    }

    /// Accepts only the canonical `YYYY-MM-DD` form of a real Monday.
    pub fn parse(key: &str) -> Option<Self> {
        let bytes = key.as_bytes();
        if bytes.len() != 10 || bytes[4] != b'-' || bytes[7] != b'-' {
            return None;
        }
        let number = |range: std::ops::Range<usize>| {
            let digits = &key[range];
            digits
                .bytes()
                .all(|byte| byte.is_ascii_digit())
                .then(|| digits.parse::<i64>().ok())
                .flatten()
        };
        let (year, month, day) = (number(0..4)?, number(5..7)?, number(8..10)?);
        let days = days_from_civil(year, month, day);
        (civil_from_days(days) == (year, month, day) && (days + 3).rem_euclid(7) == 0)
            .then_some(Self(days * SECONDS_PER_DAY))
    }
}

// Howard Hinnant's civil-calendar conversions.
fn days_from_civil(year: i64, month: i64, day: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let year_of_era = year.rem_euclid(400);
    let shifted_month = (month + 9) % 12;
    let day_of_year = (153 * shifted_month + 2) / 5 + day - 1;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

fn civil_from_days(days: i64) -> (i64, i64, i64) {
    let days = days + 719_468;
    let era = days.div_euclid(146_097);
    let day_of_era = days.rem_euclid(146_097);
    let year_of_era =
        (day_of_era - day_of_era / 1_460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let shifted_month = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * shifted_month + 2) / 5 + 1;
    let month = if shifted_month < 10 {
        shifted_month + 3
    } else {
        shifted_month - 9
    };
    (year_of_era + era * 400 + i64::from(month <= 2), month, day)
}

/// One stored counter row.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Count {
    pub metric: Metric,
    pub dimension: String,
    pub count: u64,
}

fn percent(numerator: u64, denominator: u64) -> String {
    if denominator == 0 {
        return "n/a".into();
    }
    let tenths =
        (u128::from(numerator) * 1_000 + u128::from(denominator) / 2) / u128::from(denominator);
    format!("{}.{}%", tenths / 10, tenths % 10)
}

/// Render the weekly record. The text depends only on its inputs, so the same
/// counters always produce the same bytes.
pub fn readout(app_name: &str, week: Week, counts: &[Count]) -> String {
    let mut totals: BTreeMap<(Metric, &str), u64> = BTreeMap::new();
    for row in counts {
        *totals
            .entry((row.metric, row.dimension.as_str()))
            .or_default() += row.count;
    }
    let total = |metric: Metric| -> u64 {
        totals
            .range((metric, "")..)
            .take_while(|((candidate, _), _)| *candidate == metric)
            .map(|(_, count)| *count)
            .sum()
    };
    let dimension = |metric: Metric, dimension: &str| -> u64 {
        totals.get(&(metric, dimension)).copied().unwrap_or(0)
    };

    let mut out = String::new();
    let _ = writeln!(
        out,
        "{app_name} weekly record, week of {} (Monday to Sunday, UTC)",
        week.key()
    );
    let _ = writeln!(out, "Aggregate counts only. No member identifiers.");

    let _ = writeln!(out, "\nActivation");
    let _ = writeln!(out, "  Accounts created: {}", total(Metric::AccountCreated));
    let _ = writeln!(out, "  First uploads: {}", total(Metric::FirstUpload));

    let signin_ok = total(Metric::SigninSucceeded);
    let signin_attempts = signin_ok + total(Metric::SigninFailed);
    let _ = writeln!(out, "\nSign-in");
    let _ = writeln!(
        out,
        "  Succeeded: {signin_ok} of {signin_attempts} attempts ({})",
        percent(signin_ok, signin_attempts)
    );

    let transfer_ok = total(Metric::TransferSucceeded);
    let transfer_attempts = transfer_ok + total(Metric::TransferFailed);
    let _ = writeln!(out, "\nTransfers");
    let _ = writeln!(
        out,
        "  Succeeded: {transfer_ok} of {transfer_attempts} attempts ({})",
        percent(transfer_ok, transfer_attempts)
    );
    let gate = if transfer_attempts < TRANSFER_GATE_MIN_ATTEMPTS {
        format!(
            "not evaluated, {transfer_attempts} of {TRANSFER_GATE_MIN_ATTEMPTS} attempts needed"
        )
    } else if u128::from(transfer_ok) * 1_000
        >= u128::from(TRANSFER_GATE_MIN_TENTHS) * u128::from(transfer_attempts)
    {
        "met".into()
    } else {
        "not met".into()
    };
    let _ = writeln!(out, "  Beta gate (99% of at least 200 attempts): {gate}");

    let _ = writeln!(out, "\nErrors by route (4xx excludes 404 and 429)");
    let routes: Vec<&str> = {
        let mut routes: Vec<&str> = totals
            .keys()
            .filter(|(metric, _)| matches!(metric, Metric::ErrorClient | Metric::ErrorServer))
            .map(|(_, route)| *route)
            .collect();
        routes.sort_unstable();
        routes.dedup();
        routes
    };
    if routes.is_empty() {
        let _ = writeln!(out, "  None recorded");
    }
    for route in routes {
        let _ = writeln!(
            out,
            "  {route}: 4xx {}, 5xx {}",
            dimension(Metric::ErrorClient, route),
            dimension(Metric::ErrorServer, route)
        );
    }

    let started = total(Metric::UpgradeStarted);
    let completed = total(Metric::UpgradeCompleted);
    let _ = writeln!(out, "\nUpgrades");
    let _ = writeln!(out, "  Checkouts started: {started}");
    let _ = writeln!(
        out,
        "  Completed: {completed} ({} of started)",
        percent(completed, started)
    );

    let _ = writeln!(out, "\nSupport");
    let _ = writeln!(
        out,
        "  Reports received: {}",
        total(Metric::SupportReceived)
    );
    let _ = writeln!(out, "  Resolved: {}", total(Metric::SupportResolved));
    for bucket in RESPONSE_BUCKETS {
        let label = match bucket {
            "le4h" => "within 4 hours",
            "le24h" => "4 to 24 hours",
            "le72h" => "24 to 72 hours",
            _ => "after 72 hours",
        };
        let _ = writeln!(
            out,
            "    Resolved {label}: {}",
            dimension(Metric::SupportResolved, bucket)
        );
    }
    out
}

#[cfg(test)]
mod tests;
