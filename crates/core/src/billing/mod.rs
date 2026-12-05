//! Catalog, shared storage entitlements, and test-mode usage billing.

mod catalog;
mod dunning;
mod meter;

pub use catalog::{App, Bundle, Catalog, Entitlements, Offer, StandaloneOffers, Subscriptions};
pub use dunning::{
    Access, Cycle, CycleState, DunningPolicy, Notice, Phase, Transition, UNKNOWN as UNKNOWN_INVOICE,
};
pub use meter::{BillingPeriod, StorageEvent, StorageMeter, StorageTerms, StorageUsage};

use sha2::{Digest, Sha256};
use std::collections::{hash_map::Entry, HashMap};
use std::future::Future;

const BYTES_PER_GB: u64 = 1_000_000_000;

#[derive(Clone, PartialEq, Eq, Hash)]
pub struct AccountId(String);

impl AccountId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    /// Derive the billing key from a verified OIDC issuer and subject.
    pub fn from_oidc(issuer: &str, subject: &str) -> Self {
        let mut digest = Sha256::new();
        digest.update(b"billing-oidc-v1\0");
        digest.update((issuer.len() as u64).to_be_bytes());
        digest.update(issuer.as_bytes());
        digest.update(subject.as_bytes());
        Self(format!("{:x}", digest.finalize()))
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BillingError {
    AppUnavailable(App),
    BundleUnavailable,
    InvalidPeriod,
    EventOutsidePeriod,
    ConflictingEventId,
    ConflictingEventPosition,
    ConflictingCharge,
    Overflow,
}

impl std::fmt::Display for BillingError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::AppUnavailable(app) => write!(f, "{app:?} is unavailable"),
            Self::BundleUnavailable => f.write_str("the bundle has no launched apps"),
            Self::InvalidPeriod => f.write_str("billing period must span 1 second to 31 days"),
            Self::EventOutsidePeriod => f.write_str("storage event is outside the billing period"),
            Self::ConflictingEventId => f.write_str("storage event ID already has another payload"),
            Self::ConflictingEventPosition => {
                f.write_str("another storage event has this position")
            }
            Self::ConflictingCharge => f.write_str("this period already has a different charge"),
            Self::Overflow => f.write_str("billing amount or allowance exceeds supported units"),
        }
    }
}

impl std::error::Error for BillingError {}

/// Submit a settled USD storage charge, idempotently by account and period.
pub trait StorageChargeSink {
    type Error;

    fn submit(
        &mut self,
        account: &AccountId,
        period: BillingPeriod,
        cents: u64,
    ) -> impl Future<Output = Result<(), Self::Error>>;
}

/// In-memory charge sink for synthetic test-mode accounts.
#[derive(Default)]
pub struct FakeStorageChargeSink {
    charges: HashMap<(AccountId, BillingPeriod), u64>,
}

impl StorageChargeSink for FakeStorageChargeSink {
    type Error = BillingError;

    async fn submit(
        &mut self,
        account: &AccountId,
        period: BillingPeriod,
        cents: u64,
    ) -> Result<(), Self::Error> {
        match self.charges.entry((account.clone(), period)) {
            Entry::Vacant(entry) => {
                entry.insert(cents);
                Ok(())
            }
            Entry::Occupied(entry) if *entry.get() == cents => Ok(()),
            Entry::Occupied(_) => Err(BillingError::ConflictingCharge),
        }
    }
}

#[cfg(test)]
mod tests;
