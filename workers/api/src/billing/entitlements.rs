use std::collections::BTreeSet;

use serde::Serialize;
use suite_core::billing::{Access, AccountId, App, Catalog, Notice, Subscriptions};
use worker::Result;

use super::{
    store::EntitlementRow,
    stripe::{Price, SubscriptionStatus},
    unavailable, Billing, Plan,
};

const APP_BITS: [(App, u8); 4] = [
    (App::Drive, 1),
    (App::Docs, 2),
    (App::Sheets, 4),
    (App::Mail, 8),
];

#[derive(Serialize)]
pub(super) struct View<'a> {
    pub account_id: &'a str,
    pub active_plans: BTreeSet<Plan>,
    pub bundle_active: bool,
    pub apps: BTreeSet<App>,
    pub included_storage_bytes: u64,
    pub export_apps: BTreeSet<App>,
    /// Present only while a failed renewal is open (`BILLING_DUNNING_ENABLED`).
    #[serde(skip_serializing_if = "Option::is_none")]
    access: Option<Access>,
    #[serde(skip_serializing_if = "Option::is_none")]
    dunning: Option<Notice>,
}

impl<'a> View<'a> {
    pub fn from_rows(
        account: &'a AccountId,
        catalog: &Catalog,
        rows: &[EntitlementRow],
        request_id: &str,
    ) -> Result<Self> {
        let active_plans: BTreeSet<_> = rows
            .iter()
            .filter_map(|row| row.active_plan)
            .filter(|plan| plan.entitlements(catalog).is_some())
            .collect();
        let mut subscriptions = Subscriptions::default();
        for &plan in &active_plans {
            plan.add_to(&mut subscriptions);
        }
        let entitlements = catalog.resolve(&subscriptions).map_err(|_| unavailable())?;
        let export_mask = rows.iter().fold(0, |mask, row| mask | row.export_apps);
        let export_apps = APP_BITS
            .into_iter()
            .filter_map(|(app, bit)| {
                (export_mask & bit != 0 || entitlements.apps.contains(&app)).then_some(app)
            })
            .collect();
        let dunning = super::dunning::active_notice(rows, !active_plans.is_empty(), request_id);
        let access = dunning.as_ref().map(|notice| notice.access);
        Ok(Self {
            account_id: account.as_str(),
            active_plans,
            bundle_active: subscriptions.bundle,
            apps: entitlements.apps,
            included_storage_bytes: entitlements.included_storage_bytes,
            export_apps,
            access,
            dunning,
        })
    }

    pub(super) fn access(&self) -> Option<Access> {
        self.access
    }

    #[cfg(test)]
    pub(super) fn dunning(&self) -> Option<&Notice> {
        self.dunning.as_ref()
    }

    #[cfg(test)]
    pub(super) fn for_apps(
        account_id: &'a str,
        apps: BTreeSet<App>,
        export_apps: BTreeSet<App>,
    ) -> Self {
        Self {
            account_id,
            active_plans: BTreeSet::new(),
            bundle_active: false,
            apps,
            included_storage_bytes: 0,
            export_apps,
            access: None,
            dunning: None,
        }
    }
}

pub(super) struct Grant {
    pub plan: Option<Plan>,
    pub terminal: bool,
    pub export_apps: u8,
}

impl Grant {
    fn new(
        row: &EntitlementRow,
        plan: Option<Plan>,
        status: SubscriptionStatus,
        catalog: &Catalog,
    ) -> Self {
        let mut export_apps = 0;
        if row.entitlement_revision == 0 {
            let purchased = row.checkout.plan;
            export_apps |= purchased.app().map_or_else(
                || plan_bits(purchased, catalog),
                |app| app_bits(&[app].into()),
            );
        }
        for plan in [row.active_plan, plan].into_iter().flatten() {
            export_apps |= plan_bits(plan, catalog);
        }
        Self {
            plan,
            terminal: status == SubscriptionStatus::Terminal,
            export_apps,
        }
    }
}

fn plan_bits(plan: Plan, catalog: &Catalog) -> u8 {
    plan.entitlements(catalog)
        .map_or(0, |view| app_bits(&view.apps))
}

fn app_bits(apps: &BTreeSet<App>) -> u8 {
    APP_BITS
        .into_iter()
        .filter(|(app, _)| apps.contains(app))
        .fold(0, |mask, (_, bit)| mask | bit)
}

fn configured_replacement(price: &Price, catalog: &Catalog) -> Option<Plan> {
    Plan::ALL.into_iter().find(|&plan| {
        price
            .lookup_key
            .as_deref()
            .is_some_and(|key| plan.matches_price_key(key))
            && plan
                .entitlements(catalog)
                .is_some_and(|offer| Some(offer.monthly_cents) == price.unit_amount)
    })
}

impl Billing<'_> {
    pub(super) async fn account_entitlements(
        &self,
        sub: &str,
        catalog: &Catalog,
    ) -> Result<Vec<EntitlementRow>> {
        let rows = self.initialized_entitlements(sub, catalog).await?;
        self.apply_dunning(sub, rows).await
    }

    async fn initialized_entitlements(
        &self,
        sub: &str,
        catalog: &Catalog,
    ) -> Result<Vec<EntitlementRow>> {
        let rows = self.db.entitlements(&self.issuer, sub).await?;
        let mut initialized = false;
        for row in &rows {
            if row.entitlement_revision == 0 {
                if let Some(id) = &row.checkout.stripe_subscription {
                    self.reconcile(id, None, catalog).await?;
                    initialized = true;
                }
            }
        }
        if initialized {
            self.db.entitlements(&self.issuer, sub).await
        } else {
            Ok(rows)
        }
    }

    pub(super) async fn reconcile(
        &self,
        subscription: &str,
        event: Option<&str>,
        catalog: &Catalog,
    ) -> Result<()> {
        super::until_written(async || {
            if let Some(event) = event {
                if self.db.received(event).await? {
                    return Ok(Some(()));
                }
            }
            let Some(row) = self.db.subscription(&self.issuer, subscription).await? else {
                return Ok(Some(()));
            };
            if event.is_none() && row.entitlement_revision != 0 {
                return Ok(Some(()));
            }
            let snapshot = self.stripe.subscription(subscription).await?;
            let plan = if let Some(price) = snapshot.active_price() {
                match configured_replacement(price, catalog) {
                    Some(plan) => Some(plan),
                    None if price.unit_amount == Some(row.checkout.monthly_cents) => {
                        let session = row
                            .checkout
                            .stripe_session
                            .as_deref()
                            .ok_or_else(unavailable)?;
                        (self.stripe.checkout_price(session).await? == price.id)
                            .then_some(row.checkout.plan)
                    }
                    None => None,
                }
            } else if snapshot.past_due()
                && self
                    .dunning_keeps_plan(&row, subscription, snapshot.latest_invoice())
                    .await?
            {
                row.active_plan
            } else {
                None
            };
            if matches!(
                snapshot.status(),
                SubscriptionStatus::Active | SubscriptionStatus::Terminal
            ) {
                self.dunning_close(&row.checkout.id).await?;
            }
            let grant = Grant::new(&row, plan, snapshot.status(), catalog);
            // Stripe event payloads can arrive out of order. Fetch current
            // state and retry if another fetch committed after our read.
            Ok(self
                .db
                .apply_entitlement(&row, event, grant)
                .await?
                .then_some(()))
        })
        .await
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::billing::stripe::Subscription;

    fn catalog() -> Catalog {
        let mut catalog = Catalog::from_json(include_str!(
            "../../../../crates/core/tests/fixtures/billing-test-mode.json"
        ))
        .unwrap();
        catalog.launched_apps.insert(App::Docs);
        catalog
    }

    fn row(revision: u32, active_plan: Option<Plan>, export_apps: u8) -> EntitlementRow {
        serde_json::from_value(json!({
            "id": "checkout", "plan": "bundle", "monthly_cents": 1200, "expires_at": 3600,
            "stripe_session": "cs_test_fixture", "stripe_subscription": "sub_fixture",
            "entitlement_revision": revision, "active_plan": active_plan, "export_apps": export_apps
        }))
        .unwrap()
    }

    #[test]
    fn a_current_downgrade_uses_a_catalog_price_and_keeps_removed_app_exports() {
        let catalog = catalog();
        let account = AccountId::new("account");
        let bundle = row(1, Some(Plan::Bundle), 3);
        let mut snapshot = json!({
            "id": "sub_fixture", "livemode": false, "status": "active",
            "items": {"has_more": false, "data": [{"quantity": 1, "price": {
                "id": "price_fixture", "lookup_key": "drive", "currency": "usd",
                "livemode": false, "unit_amount": catalog.standalone.drive.monthly_cents,
                "recurring": {"interval": "month", "interval_count": 1}
            }}]}
        });
        let subscription: Subscription = serde_json::from_value(snapshot.clone()).unwrap();
        let price = subscription.active_price().unwrap();
        let replacement = configured_replacement(price, &catalog);
        assert_eq!(replacement, Some(Plan::Drive));
        let grant = Grant::new(&bundle, replacement, subscription.status(), &catalog);
        let view = View::from_rows(
            &account,
            &catalog,
            &[row(2, grant.plan, grant.export_apps)],
            "req-test",
        )
        .unwrap();
        assert_eq!(view.active_plans, [Plan::Drive].into());
        assert!(!view.bundle_active);
        assert_eq!(view.apps, [App::Drive].into());
        assert_eq!(view.included_storage_bytes, 100_000_000_000);
        assert_eq!(view.export_apps, [App::Drive, App::Docs].into());

        snapshot["items"]["data"][0]["price"]["lookup_key"] = json!("suite_catalog_v2_drive");
        let subscription: Subscription = serde_json::from_value(snapshot.clone()).unwrap();
        assert_eq!(
            configured_replacement(subscription.active_price().unwrap(), &catalog),
            Some(Plan::Drive)
        );

        snapshot["items"]["data"][0]["price"]["unit_amount"] = json!(1);
        let subscription: Subscription = serde_json::from_value(snapshot.clone()).unwrap();
        assert_eq!(
            configured_replacement(subscription.active_price().unwrap(), &catalog),
            None
        );

        snapshot["status"] = json!("canceled");
        let canceled: Subscription = serde_json::from_value(snapshot).unwrap();
        assert!(canceled.active_price().is_none());
        let grant = Grant::new(&row(0, None, 0), None, canceled.status(), &catalog);
        assert!(grant.terminal);
        let view = View::from_rows(
            &account,
            &catalog,
            &[row(1, None, grant.export_apps)],
            "req-test",
        )
        .unwrap();
        assert!(view.active_plans.is_empty());
        assert!(view.apps.is_empty());
        assert_eq!(view.included_storage_bytes, 0);
        assert_eq!(view.export_apps, [App::Drive, App::Docs].into());
    }
}
