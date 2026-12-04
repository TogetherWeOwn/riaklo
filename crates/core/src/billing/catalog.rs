use std::collections::BTreeSet;

use serde::{Deserialize, Serialize};

use super::{BillingError, StorageTerms, BYTES_PER_GB};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum App {
    Drive,
    Docs,
    Sheets,
    Mail,
}

#[derive(Debug, Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Offer {
    pub monthly_cents: u64,
    pub storage_gb: u64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct StandaloneOffers {
    pub drive: Offer,
    pub docs: Offer,
    pub sheets: Offer,
    pub mail: Offer,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Bundle {
    pub apps: BTreeSet<App>,
    pub offer: Offer,
}

/// USD catalog configuration. Storage quantities use decimal GB.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Catalog {
    pub launched_apps: BTreeSet<App>,
    pub drive_evaluation: Offer,
    pub standalone: StandaloneOffers,
    pub bundle: Bundle,
    pub payg_microusd_per_gb_month: u64,
}

#[derive(Debug, Default)]
pub struct Subscriptions {
    pub drive_evaluation: bool,
    pub standalone: BTreeSet<App>,
    pub bundle: bool,
}

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Entitlements {
    pub apps: BTreeSet<App>,
    pub included_storage_bytes: u64,
    pub monthly_cents: u64,
}

impl Catalog {
    pub fn from_json(config: &str) -> Result<Self, serde_json::Error> {
        serde_json::from_str(config)
    }

    pub fn standalone_offer(&self, app: App) -> Offer {
        match app {
            App::Drive => self.standalone.drive,
            App::Docs => self.standalone.docs,
            App::Sheets => self.standalone.sheets,
            App::Mail => self.standalone.mail,
        }
    }

    /// Resolve active subscriptions into one account-wide storage pool.
    pub fn resolve(&self, subscriptions: &Subscriptions) -> Result<Entitlements, BillingError> {
        let mut result = Entitlements::default();
        if subscriptions.bundle {
            result.apps = self
                .bundle
                .apps
                .intersection(&self.launched_apps)
                .copied()
                .collect();
            if result.apps.is_empty() {
                return Err(BillingError::BundleUnavailable);
            }
            result.add(self.bundle.offer)?;
        }

        for &app in &subscriptions.standalone {
            if !self.launched_apps.contains(&app) {
                return Err(BillingError::AppUnavailable(app));
            }
            if result.apps.insert(app) {
                result.add(self.standalone_offer(app))?;
            }
        }

        if subscriptions.drive_evaluation && result.apps.insert(App::Drive) {
            if !self.launched_apps.contains(&App::Drive) {
                return Err(BillingError::AppUnavailable(App::Drive));
            }
            result.add(self.drive_evaluation)?;
        }
        Ok(result)
    }

    /// A supplied cap opts the account into PAYG with that many extra decimal GB.
    pub fn storage_terms(
        &self,
        entitlements: &Entitlements,
        extra_storage_gb: Option<u64>,
    ) -> Result<StorageTerms, BillingError> {
        StorageTerms::new(
            entitlements.included_storage_bytes,
            extra_storage_gb.unwrap_or(0),
            self.payg_microusd_per_gb_month,
        )
    }
}

impl Entitlements {
    fn add(&mut self, offer: Offer) -> Result<(), BillingError> {
        let bytes = offer
            .storage_gb
            .checked_mul(BYTES_PER_GB)
            .ok_or(BillingError::Overflow)?;
        self.included_storage_bytes = self
            .included_storage_bytes
            .checked_add(bytes)
            .ok_or(BillingError::Overflow)?;
        self.monthly_cents = self
            .monthly_cents
            .checked_add(offer.monthly_cents)
            .ok_or(BillingError::Overflow)?;
        Ok(())
    }
}
