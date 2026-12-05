use std::collections::BTreeMap;

use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{json, Value};
use suite_core::billing::{AccountId, App, Catalog};
use url::Url;
use worker::{Env, Result};

pub(crate) use super::metering::{Change as StorageChange, Rejection as StorageRejection};
use super::{
    auth,
    entitlements::View,
    metering::{Changed, Status},
    store::EntitlementRow,
    stripe, Billing, Plan,
};

pub(crate) const API_V1: &str = "/billing/v1/suite";
const APPS: [App; 3] = [App::Drive, App::Docs, App::Sheets];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Destinations {
    #[serde(deserialize_with = "destination")]
    launch: Url,
    #[serde(deserialize_with = "destination")]
    export: Url,
}

#[derive(Serialize)]
struct Link<'a> {
    app: App,
    href: &'a str,
}

#[derive(Serialize)]
struct SuiteV1<'a> {
    entitlements: &'a View<'a>,
    launcher: Vec<Link<'a>>,
    exports: Vec<Link<'a>>,
    storage: Option<Status>,
}

#[derive(Serialize)]
struct ManagePlan<'a> {
    checkout: &'a str,
    plan: Plan,
}

pub(crate) fn issuer(env: &Env) -> Result<Option<Url>> {
    if !super::paid_billing_enabled(env)
        || !enabled(env, "SUITE_NAV_ENABLED")
        || !enabled(env, "BILLING_TEST_ENABLED")
    {
        return Ok(None);
    }
    Ok(auth::account_issuer(env)?.filter(|issuer| {
        issuer.host_str().is_some_and(|host| {
            host == "localhost" || (super::test_host(host) && issuer.port().is_none())
        })
    }))
}

fn enabled(env: &Env, name: &str) -> bool {
    env.var(name).is_ok_and(|value| value.to_string() == "true")
}

fn safe_destination(url: &Url) -> bool {
    url.scheme() == "https"
        && url.host_str().is_some()
        && url.username().is_empty()
        && url.password().is_none()
}

fn destination<'de, D: Deserializer<'de>>(input: D) -> std::result::Result<Url, D::Error> {
    use serde::de::Error;
    let url = Url::parse(&String::deserialize(input)?).map_err(D::Error::custom)?;
    if safe_destination(&url) {
        Ok(url)
    } else {
        Err(D::Error::custom("Expected an HTTPS suite destination"))
    }
}

fn links<'a>(
    destinations: &'a BTreeMap<App, Destinations>,
    catalog: &Catalog,
    view: &View<'_>,
) -> (Vec<Link<'a>>, Vec<Link<'a>>) {
    let mut launcher = Vec::new();
    let mut exports = Vec::new();
    for app in APPS {
        let Some(url) = destinations.get(&app) else {
            continue;
        };
        if catalog.launched_apps.contains(&app) && view.apps.contains(&app) {
            launcher.push(Link {
                app,
                href: url.launch.as_str(),
            });
        }
        if view.export_apps.contains(&app) {
            exports.push(Link {
                app,
                href: url.export.as_str(),
            });
        }
    }
    (launcher, exports)
}

impl Billing<'_> {
    pub(super) async fn suite_view<'a>(
        &self,
        sub: &str,
        catalog: &Catalog,
        rows: &[EntitlementRow],
        view: &'a View<'a>,
    ) -> Result<serde_json::Value> {
        let destinations = match self.env.var("SUITE_APP_LINKS") {
            Ok(config) => serde_json::from_str(&config.to_string())?,
            Err(_) => BTreeMap::new(),
        };
        let (launcher, exports) = links(&destinations, catalog, view);
        let storage = if self.metering_enabled() {
            Some(self.storage_status(sub, catalog, rows, view).await?)
        } else {
            None
        };
        Ok(serde_json::to_value(SuiteV1 {
            entitlements: view,
            launcher,
            exports,
            storage,
        })?)
    }

    fn portal_configuration(&self) -> Option<String> {
        self.env
            .var("STRIPE_TEST_PORTAL_CONFIGURATION")
            .ok()
            .map(|value| value.to_string())
            .filter(|value| stripe::stripe_id(value, "bpc_"))
    }
}

fn manageable_plans(rows: &[EntitlementRow]) -> impl Iterator<Item = (ManagePlan<'_>, &str)> {
    rows.iter().filter_map(|row| {
        Some((
            ManagePlan {
                checkout: &row.checkout.id,
                plan: row.active_plan?,
            },
            row.checkout.stripe_subscription.as_deref()?,
        ))
    })
}

pub(crate) enum AccountPage {
    Render(Value),
    Activated,
    Rejected(StorageRejection),
    NotFound,
}

pub(crate) async fn account_page(
    env: &Env,
    issuer: &Url,
    request_id: &str,
    sub: &str,
    csrf_token: &str,
    close_account: bool,
    change: Option<StorageChange>,
) -> Result<AccountPage> {
    let billing = Billing::new(env, issuer, request_id)?;
    if change.is_some() && !billing.metering_enabled() {
        return Ok(AccountPage::NotFound);
    }
    let catalog = billing.catalog()?;
    let account = AccountId::from_oidc(&billing.issuer, sub);
    let rows = billing.account_entitlements(sub, &catalog).await?;
    let view = billing.entitlement_view(&account, &catalog, &rows)?;
    let storage_quote = if let Some(change) = change {
        match billing
            .change_storage(change, sub, &catalog, &rows, &view)
            .await?
        {
            Ok(Changed::Quote(quote)) => Some(quote),
            Ok(Changed::Activated { .. }) => return Ok(AccountPage::Activated),
            Err(rejection) => return Ok(AccountPage::Rejected(rejection)),
        }
    } else {
        None
    };
    let closing = billing.db.closing(sub).await?;
    let plans: Vec<_> = if billing.portal_configuration().is_some() && !closing {
        manageable_plans(&rows).map(|(plan, _)| plan).collect()
    } else {
        Vec::new()
    };
    Ok(AccountPage::Render(json!({
        "suite": billing.suite_view(sub, &catalog, &rows, &view).await?,
        "plans": plans,
        "csrf_token": csrf_token,
        "storage_quote": storage_quote,
        "close_account": close_account,
        "closing": closing,
    })))
}

pub(crate) async fn manage_plan(
    env: &Env,
    issuer: &Url,
    request_id: &str,
    sub: &str,
    checkout: &str,
) -> Result<Option<Url>> {
    let billing = Billing::new(env, issuer, request_id)?;
    let Some(configuration) = billing.portal_configuration() else {
        return Ok(None);
    };
    if billing.db.closing(sub).await? {
        return Ok(None);
    }
    let rows = billing.db.entitlements(&billing.issuer, sub).await?;
    let Some((_, subscription)) =
        manageable_plans(&rows).find(|(plan, _)| plan.checkout == checkout)
    else {
        return Ok(None);
    };
    let return_url = issuer.join("/account/plan")?;
    billing
        .stripe
        .portal(subscription, &configuration, &return_url)
        .await
        .map(Some)
}

/// Stops every stored subscription from charging again before an account closes,
/// so a closed account is never billed again. Does nothing while paid billing
/// is off. A failure leaves the account open for the member to retry.
pub(crate) async fn end_renewals(env: &Env, request_id: &str, sub: &str) -> Result<()> {
    if !super::paid_billing_enabled(env) {
        return Ok(());
    }
    let issuer = auth::account_issuer(env)?.ok_or_else(super::unavailable)?;
    let billing = Billing::new(env, &issuer, request_id)?;
    let rows = billing.db.entitlements(&billing.issuer, sub).await?;
    for subscription in renewing_subscriptions(&rows) {
        billing.stripe.end_renewal(subscription).await?;
    }
    Ok(())
}

/// Every Stripe subscription on the account, including ones that are past due
/// or on an unknown price. Stripe could still charge those.
fn renewing_subscriptions(rows: &[EntitlementRow]) -> impl Iterator<Item = &str> {
    rows.iter()
        .filter_map(|row| row.checkout.stripe_subscription.as_deref())
}

pub(crate) fn renewals_apply(env: &Env) -> bool {
    super::paid_billing_enabled(env)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::collections::BTreeSet;

    #[test]
    fn closing_stops_every_subscription_even_when_no_plan_is_active() {
        let rows: Vec<EntitlementRow> = serde_json::from_value(json!([
            {"id":"a","plan":"drive","monthly_cents":600,"expires_at":1,
             "stripe_session":"cs_test_a","stripe_subscription":"sub_active",
             "entitlement_revision":2,"active_plan":"drive","export_apps":1},
            {"id":"b","plan":"drive","monthly_cents":600,"expires_at":1,
             "stripe_session":"cs_test_b","stripe_subscription":"sub_past_due",
             "entitlement_revision":1,"active_plan":null,"export_apps":0},
            {"id":"c","plan":"drive","monthly_cents":600,"expires_at":1,
             "stripe_session":null,"stripe_subscription":null,
             "entitlement_revision":0,"active_plan":null,"export_apps":0}
        ]))
        .unwrap();
        assert_eq!(manageable_plans(&rows).count(), 1);
        assert_eq!(
            renewing_subscriptions(&rows).collect::<Vec<_>>(),
            ["sub_active", "sub_past_due"]
        );
    }

    #[test]
    fn launcher_requires_both_flags_and_entitlements_but_exports_survive() {
        let mut catalog = Catalog::from_json(include_str!(
            "../../../../crates/core/tests/fixtures/billing-test-mode.json"
        ))
        .unwrap();
        let destinations = APPS
            .into_iter()
            .map(|app| {
                (
                    app,
                    Destinations {
                        launch: Url::parse("https://app.example.test/").unwrap(),
                        export: Url::parse("https://app.example.test/export").unwrap(),
                    },
                )
            })
            .collect();
        for launch_mask in 0..8 {
            catalog.launched_apps = selected_apps(launch_mask);
            for entitlement_mask in 0..8 {
                let view = View {
                    account_id: "member",
                    active_plans: BTreeSet::new(),
                    bundle_active: false,
                    apps: selected_apps(entitlement_mask),
                    included_storage_bytes: 0,
                    export_apps: APPS.into_iter().collect(),
                    access: None,
                    dunning: None,
                };
                let (launcher, exports) = links(&destinations, &catalog, &view);
                assert_eq!(
                    launcher
                        .into_iter()
                        .map(|link| link.app)
                        .collect::<BTreeSet<_>>(),
                    selected_apps(launch_mask & entitlement_mask),
                );
                assert_eq!(
                    exports.into_iter().map(|link| link.app).collect::<Vec<_>>(),
                    APPS
                );
            }
        }
        assert!(!safe_destination(
            &Url::parse("javascript:alert(1)").unwrap()
        ));
        assert!(!safe_destination(
            &Url::parse("https://a:b@example.test/").unwrap()
        ));
    }

    fn selected_apps(mask: u8) -> BTreeSet<App> {
        APPS.into_iter()
            .enumerate()
            .filter_map(|(bit, app)| (mask & (1 << bit) != 0).then_some(app))
            .collect()
    }

    #[test]
    fn only_a_linked_active_subscription_is_manageable() {
        let rows: Vec<EntitlementRow> = serde_json::from_value(json!([
            {"id":"current","plan":"bundle","monthly_cents":1200,"expires_at":1,
             "stripe_subscription":"sub_current","entitlement_revision":1,"active_plan":"bundle","export_apps":7},
            {"id":"canceled","plan":"drive","monthly_cents":600,"expires_at":1,
             "stripe_subscription":"sub_canceled","entitlement_revision":2,"export_apps":1},
            {"id":"pending","plan":"docs","monthly_cents":500,"expires_at":1,
             "entitlement_revision":0,"export_apps":0}
        ])).unwrap();
        let mut plans = manageable_plans(&rows);
        let (plan, subscription) = plans.next().unwrap();
        assert_eq!(plan.checkout, "current");
        assert_eq!(subscription, "sub_current");
        assert!(plans.next().is_none());
    }
}
