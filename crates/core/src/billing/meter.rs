use std::collections::{BTreeMap, HashMap};

use super::{AccountId, BillingError, BYTES_PER_GB};

/// A half-open monthly billing window in UTC Unix seconds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct BillingPeriod {
    start: u64,
    end: u64,
}

impl BillingPeriod {
    pub fn new(start: u64, end: u64) -> Result<Self, BillingError> {
        if !(1..=31 * 86_400).contains(&end.saturating_sub(start)) {
            return Err(BillingError::InvalidPeriod);
        }
        Ok(Self { start, end })
    }

    pub fn duration_seconds(self) -> u64 {
        self.end - self.start
    }

    pub fn start(self) -> u64 {
        self.start
    }

    pub fn end(self) -> u64 {
        self.end
    }

    /// Divide a usage numerator in byte-seconds by this value to get decimal GB-months.
    pub fn gb_month_byte_seconds(self) -> u128 {
        u128::from(BYTES_PER_GB) * u128::from(self.duration_seconds())
    }
}

#[derive(Debug, Clone, Copy)]
pub struct StorageTerms {
    included_bytes: u64,
    extra_bytes: u64,
    rate_microusd: u64,
}

impl StorageTerms {
    pub(super) fn new(
        included_bytes: u64,
        extra_gb: u64,
        rate_microusd: u64,
    ) -> Result<Self, BillingError> {
        let extra_bytes = extra_gb
            .checked_mul(BYTES_PER_GB)
            .ok_or(BillingError::Overflow)?;
        included_bytes
            .checked_add(extra_bytes)
            .ok_or(BillingError::Overflow)?;
        Ok(Self {
            included_bytes,
            extra_bytes,
            rate_microusd,
        })
    }

    /// Maximum total retained bytes to admit for the account.
    pub fn storage_limit_bytes(self) -> u64 {
        self.included_bytes + self.extra_bytes
    }

    /// Check the projected account-wide retained bytes at write admission.
    pub fn allows_write(self, projected_retained_bytes: u64) -> bool {
        projected_retained_bytes <= self.storage_limit_bytes()
    }
}

#[derive(Debug)]
pub struct StorageEvent {
    pub id: String,
    pub at: u64,
    /// Authoritative order for multiple snapshots in the same second.
    pub sequence: u64,
    /// Absolute retained bytes across all enabled apps after the change.
    pub total_bytes: u64,
}

#[derive(Debug, PartialEq, Eq)]
pub struct StorageUsage {
    pub stored_byte_seconds: u128,
    pub overage_byte_seconds: u128,
    pub charge_cents: u64,
}

/// In-memory ledger for one account and one billing period.
pub struct StorageMeter {
    account: AccountId,
    period: BillingPeriod,
    opening_bytes: u64,
    balances: BTreeMap<(u64, u64), u64>,
    positions: HashMap<String, (u64, u64)>,
}

impl StorageMeter {
    pub fn new(account: AccountId, period: BillingPeriod, opening_bytes: u64) -> Self {
        Self {
            account,
            period,
            opening_bytes,
            balances: BTreeMap::new(),
            positions: HashMap::new(),
        }
    }

    pub fn account_id(&self) -> &AccountId {
        &self.account
    }

    pub fn period(&self) -> BillingPeriod {
        self.period
    }

    /// Record a snapshot, returning false for an exact retry.
    pub fn record(&mut self, event: StorageEvent) -> Result<bool, BillingError> {
        if !(self.period.start..self.period.end).contains(&event.at) {
            return Err(BillingError::EventOutsidePeriod);
        }

        let position = (event.at, event.sequence);
        if let Some(&known_position) = self.positions.get(&event.id) {
            if position == known_position
                && self.balances.get(&position) == Some(&event.total_bytes)
            {
                return Ok(false);
            }
            return Err(BillingError::ConflictingEventId);
        }
        if self.balances.contains_key(&position) {
            return Err(BillingError::ConflictingEventPosition);
        }

        self.balances.insert(position, event.total_bytes);
        self.positions.insert(event.id, position);
        Ok(true)
    }

    /// Integrate retained bytes and overage over the period, carrying the last balance to its end.
    pub fn quote(&self, terms: StorageTerms) -> Result<StorageUsage, BillingError> {
        self.quote_from(terms, self.period.start)
    }

    /// Project usage from the member's opt-in onward at the monthly rate.
    /// Earlier snapshots establish the opening balance for the opt-in window.
    pub fn quote_from(
        &self,
        terms: StorageTerms,
        starts_at: u64,
    ) -> Result<StorageUsage, BillingError> {
        if !(self.period.start..self.period.end).contains(&starts_at) {
            return Err(BillingError::EventOutsidePeriod);
        }
        let mut cursor = starts_at;
        let mut bytes = self
            .balances
            .range(..(starts_at, 0))
            .next_back()
            .map_or(self.opening_bytes, |(_, &bytes)| bytes);
        let mut stored = 0;
        let mut overage = 0;
        let mut billable = 0;
        let changes = self
            .balances
            .range((starts_at, 0)..)
            .map(|(&(at, _), &next_bytes)| (at, next_bytes))
            .chain(std::iter::once((self.period.end, 0)));
        for (at, next_bytes) in changes {
            let duration = at - cursor;
            let excess_bytes = bytes.saturating_sub(terms.included_bytes);
            stored += byte_seconds(bytes, duration);
            overage += byte_seconds(excess_bytes, duration);
            billable += byte_seconds(excess_bytes.min(terms.extra_bytes), duration);
            cursor = at;
            bytes = next_bytes;
        }

        let gb_month = self.period.gb_month_byte_seconds();
        let rate = u128::from(terms.rate_microusd);
        // Divide before multiplying the whole portion to keep large valid inputs in range.
        let micros = billable / gb_month * rate + (billable % gb_month * rate) / gb_month;
        let cents = (micros + 5_000) / 10_000;
        Ok(StorageUsage {
            stored_byte_seconds: stored,
            overage_byte_seconds: overage,
            charge_cents: u64::try_from(cents).map_err(|_| BillingError::Overflow)?,
        })
    }
}

fn byte_seconds(bytes: u64, seconds: u64) -> u128 {
    u128::from(bytes) * u128::from(seconds)
}
