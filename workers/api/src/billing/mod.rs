mod dunning;
mod entitlements;
mod metering;
mod reconciliation;
mod store;
mod stripe;
pub(crate) mod suite;

use serde::{Deserialize, Serialize};
use serde_json::json;
use suite_core::billing::{AccountId, App, Catalog, Entitlements, Subscriptions};
use worker::{Env, Error, Method, Request, Response, Result};

use crate::{auth, weekly};
use store::{Checkout, Store};
use stripe::{Event, Session, Stripe};
use suite_core::weekly::Metric;

const CHECKOUT_TTL: u64 = 3600;
const ENTITLEMENTS_V1: &str = "/billing/v1/entitlements";

#[derive(Clone, Copy, Debug, Deserialize, Serialize, Eq, Ord, PartialEq, PartialOrd)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Plan {
    Drive,
    Docs,
    Sheets,
    Mail,
    Bundle,
}

impl Plan {
    const ALL: [Self; 5] = [
        Self::Drive,
        Self::Docs,
        Self::Sheets,
        Self::Mail,
        Self::Bundle,
    ];

    pub(crate) fn key(self) -> &'static str {
        match self {
            Self::Drive => "drive",
            Self::Docs => "docs",
            Self::Sheets => "sheets",
            Self::Mail => "mail",
            Self::Bundle => "bundle",
        }
    }

    fn matches_price_key(self, key: &str) -> bool {
        let plan = key.strip_prefix("suite_catalog_v2_").unwrap_or(key);
        plan == self.key()
    }

    fn label(self) -> &'static str {
        match self {
            Self::Drive => "Drive",
            Self::Docs => "Docs",
            Self::Sheets => "Sheets",
            Self::Mail => "Mail",
            Self::Bundle => "Suite bundle",
        }
    }

    fn app(self) -> Option<App> {
        match self {
            Self::Drive => Some(App::Drive),
            Self::Docs => Some(App::Docs),
            Self::Sheets => Some(App::Sheets),
            Self::Mail => Some(App::Mail),
            Self::Bundle => None,
        }
    }

    fn add_to(self, subscriptions: &mut Subscriptions) {
        match self.app() {
            Some(app) => {
                subscriptions.standalone.insert(app);
            }
            None => subscriptions.bundle = true,
        }
    }

    pub(crate) fn entitlements(self, catalog: &Catalog) -> Option<Entitlements> {
        let mut subscriptions = Subscriptions::default();
        self.add_to(&mut subscriptions);
        catalog.resolve(&subscriptions).ok()
    }

    fn conflicts(self, catalog: &Catalog, entitlements: &Entitlements) -> String {
        Self::ALL
            .into_iter()
            .filter(|&plan| {
                plan == self
                    || plan
                        .entitlements(catalog)
                        .is_some_and(|other| !other.apps.is_disjoint(&entitlements.apps))
            })
            .fold(String::from("|"), |mut keys, plan| {
                keys.push_str(plan.key());
                keys.push('|');
                keys
            })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CheckoutRequest {
    plan: Plan,
}

struct Billing<'a> {
    env: &'a Env,
    issuer: String,
    stripe: Stripe,
    db: Store,
    request_id: &'a str,
}

pub(super) async fn serve(req: Request, env: &Env, request_id: &str) -> Result<Response> {
    let result = async {
        let issuer = if req.path() == suite::API_V1 {
            suite::issuer(env)?
        } else {
            test_issuer(env)?
        };
        if let Some(issuer) = issuer {
            if req.url()?.origin() == issuer.origin() {
                return Billing::new(env, &issuer, request_id)?.route(req).await;
            }
        }
        api_error("not_found", 404, request_id)
    }
    .await;
    result.or_else(|_| api_error("billing_unavailable", 503, request_id))
}

fn paid_billing_enabled(env: &Env) -> bool {
    env.var("PAID_BILLING_ENABLED")
        .is_ok_and(|value| value.to_string() == "true")
}

fn test_issuer(env: &Env) -> Result<Option<url::Url>> {
    if paid_billing_enabled(env)
        && env
            .var("BILLING_TEST_ENABLED")
            .is_ok_and(|value| value.to_string() == "true")
    {
        return Ok(auth::account_issuer(env)?.filter(test_issuer_origin));
    }
    Ok(None)
}

pub(super) fn reconciliation_cron(env: &Env, cron: &str) -> bool {
    paid_billing_enabled(env)
        && env
            .var("BILLING_RECON_TEST_CRON")
            .is_ok_and(|value| value.to_string() == cron)
}

pub(super) async fn run_reconciliation(env: &Env, checked_at: u64, request_id: &str) -> Result<()> {
    reconciliation::run(env, checked_at, request_id).await
}

/// A billing test issuer is a `ts-*` workers.dev site, or the local Worker on
/// `localhost` that the journey tests start. Production's issuer is neither.
fn test_issuer_origin(issuer: &url::Url) -> bool {
    issuer
        .host_str()
        .is_some_and(|host| host == "localhost" || (test_host(host) && issuer.port().is_none()))
}

fn test_host(host: &str) -> bool {
    let labels: Vec<_> = host.split('.').collect();
    matches!(labels.as_slice(), [name, _, "workers", "dev"] if name.starts_with("ts-"))
}

impl<'a> Billing<'a> {
    fn new(env: &'a Env, issuer: &url::Url, request_id: &'a str) -> Result<Self> {
        if !paid_billing_enabled(env) {
            return Err(unavailable());
        }
        let key = env.secret("STRIPE_TEST_SECRET_KEY")?.to_string();
        if !stripe::stripe_id(&key, "sk_test_") && !stripe::stripe_id(&key, "rk_test_") {
            return Err(unavailable());
        }
        Ok(Self {
            env,
            issuer: issuer.origin().ascii_serialization(),
            stripe: Stripe(key),
            db: Store(env.d1("ACCOUNTS_DB")?),
            request_id,
        })
    }

    async fn route(&self, mut req: Request) -> Result<Response> {
        let path = req.path();
        if req.method() == Method::Post && path == "/billing/webhook" {
            return self.webhook(&mut req).await;
        }
        let storage_route = metering::Route::match_request(req.method(), &path);
        if storage_route.is_some() && !self.metering_enabled() {
            return self.error("not_found", 404);
        }
        if storage_route == Some(metering::Route::Snapshot) {
            return self.publish_storage_snapshot(&mut req).await;
        }
        if storage_route.is_none()
            && !matches!(
                (req.method(), path.as_str()),
                (Method::Post, "/billing/checkout")
                    | (
                        Method::Get,
                        "/billing/entitlements"
                            | ENTITLEMENTS_V1
                            | "/billing/v1/offers"
                            | suite::API_V1
                    )
            )
        {
            return self.error("not_found", 404);
        }
        let Some(sub) = auth::bearer_subject(&req, self.env).await? else {
            let response = self.error("invalid_token", 401)?;
            response
                .headers()
                .set("WWW-Authenticate", r#"Bearer error="invalid_token""#)?;
            return Ok(response);
        };
        let account = AccountId::from_oidc(&self.issuer, &sub);
        if !self
            .env
            .rate_limiter("AUTH_RATE")?
            .limit(format!("billing:{}", account.as_str()))
            .await?
            .success
        {
            return self.error("rate_limited", 429);
        }
        let catalog = self.catalog()?;
        if path == "/billing/v1/offers" {
            let offers: Vec<_> = Plan::ALL
                .into_iter()
                .filter_map(|plan| {
                    plan.entitlements(&catalog).map(|offer| {
                        json!({
                            "plan": plan,
                            "apps": offer.apps,
                            "included_storage_bytes": offer.included_storage_bytes,
                            "monthly_cents": offer.monthly_cents,
                        })
                    })
                })
                .collect();
            return Response::from_json(&json!({"currency": "usd", "offers": offers}));
        }
        if path == "/billing/checkout" {
            let Some(input) = auth::read_body(&mut req, "application/json", 1024)
                .await?
                .and_then(|body| serde_json::from_str::<CheckoutRequest>(&body).ok())
            else {
                return self.error("invalid_checkout", 400);
            };
            return self.checkout(&sub, &catalog, input.plan).await;
        }

        let rows = self.account_entitlements(&sub, &catalog).await?;
        let view = self.entitlement_view(&account, &catalog, &rows)?;
        if path == suite::API_V1 {
            return Response::from_json(&self.suite_view(&sub, &catalog, &rows, &view).await?);
        }
        if let Some(route) = storage_route {
            return self
                .storage(route, &mut req, &sub, &catalog, &rows, &view)
                .await;
        }
        if path == ENTITLEMENTS_V1 {
            return Response::from_json(&view);
        }
        Response::from_json(&json!({
            "account_id": view.account_id,
            "apps": view.apps,
            "included_storage_bytes": view.included_storage_bytes
        }))
    }

    fn catalog(&self) -> Result<Catalog> {
        Ok(Catalog::from_json(
            &self.env.var("BILLING_CATALOG")?.to_string(),
        )?)
    }

    async fn checkout(&self, sub: &str, catalog: &Catalog, plan: Plan) -> Result<Response> {
        let Some(entitlements) = plan.entitlements(catalog) else {
            return self.error("plan_unavailable", 422);
        };
        if self.db.closing(sub).await? {
            return self.error("account_closing", 409);
        }
        let cents = entitlements.monthly_cents;
        if !(50..=99_999_999).contains(&cents) {
            return Err(unavailable());
        }
        let pending = self
            .account_entitlements(sub, catalog)
            .await?
            .into_iter()
            .map(|row| row.checkout)
            .find(|checkout| checkout.stripe_subscription.is_none());
        let expires_at = now() + CHECKOUT_TTL;
        if let Some(pending) = pending {
            let session = match &pending.stripe_session {
                Some(id) => {
                    let session = self.stripe.session(id).await?;
                    if !session.matches(&pending) {
                        return Err(unavailable());
                    }
                    Some(session)
                }
                None => None,
            };
            if session
                .as_ref()
                .is_some_and(|session| session.status == "expired")
                || (session.is_none() && pending.expires_at <= now())
            {
                self.db.close(&pending).await?;
            } else if pending.plan != plan {
                return self.error("checkout_pending", 409);
            } else {
                return self.checkout_url(pending, session).await;
            }
        }
        let conflicts = plan.conflicts(catalog, &entitlements);
        let Some(checkout) = self
            .db
            .reserve(&self.issuer, sub, plan, cents, &conflicts, expires_at)
            .await?
        else {
            return self.error("plan_or_checkout_exists", 409);
        };
        self.checkout_url(checkout, None).await
    }

    async fn checkout_url(&self, checkout: Checkout, session: Option<Session>) -> Result<Response> {
        let session = match session {
            Some(session) => session,
            None => self.stripe.start(&self.issuer, &checkout).await?,
        };
        if !session.matches(&checkout) {
            return Err(unavailable());
        }
        if session.status == "complete" || checkout.expires_at <= now() {
            return self.error("checkout_pending", 409);
        }
        let url = session.open_url().ok_or_else(unavailable)?;
        // A customer can only use the URL after the Stripe session is durably attached.
        if !self.db.attach(&checkout.id, &session.id, now()).await? {
            return self.error("checkout_pending", 409);
        }
        self.count_once(Metric::UpgradeStarted, &checkout.id).await;
        Response::from_json(&json!({ "url": url.as_str() }))
    }

    async fn webhook(&self, req: &mut Request) -> Result<Response> {
        let secret = self.env.secret("STRIPE_WEBHOOK_SECRET")?.to_string();
        if !stripe::stripe_id(&secret, "whsec_") {
            return Err(unavailable());
        }
        let Some(signature) = req.headers().get("stripe-signature")? else {
            return self.error("invalid_signature", 400);
        };
        let Some(body) = auth::read_body(req, "application/json", 256 * 1024).await? else {
            return self.error("invalid_event", 400);
        };
        if !stripe::valid_signature(&secret, &signature, body.as_bytes(), now()) {
            return self.error("invalid_signature", 400);
        }
        let Ok(event) = serde_json::from_str::<Event>(&body) else {
            return self.error("invalid_event", 400);
        };
        if event.livemode {
            return self.error("test_mode_required", 400);
        }
        if !stripe::stripe_id(&event.id, "evt_") {
            return self.error("invalid_event", 400);
        }
        if matches!(
            event.kind.as_str(),
            "customer.subscription.created"
                | "customer.subscription.updated"
                | "customer.subscription.deleted"
                | "customer.subscription.paused"
                | "customer.subscription.resumed"
        ) {
            let object = &event.data.object;
            let Some(id) = object["id"]
                .as_str()
                .filter(|id| stripe::stripe_id(id, "sub_"))
            else {
                return self.error("invalid_subscription_event", 400);
            };
            if object["livemode"].as_bool() != Some(false) {
                return self.error("test_mode_required", 400);
            }
            self.audit_delivery(&event, id, id).await?;
            self.reconcile(id, Some(&event.id), &self.catalog()?)
                .await?;
            return Response::ok("received");
        }
        if dunning::enabled(self.env)
            && matches!(
                event.kind.as_str(),
                "invoice.payment_failed" | "invoice.paid"
            )
        {
            if let Some(response) = self.dunning_event(&event).await? {
                return Ok(response);
            }
        }
        if reconciliation::enabled(self.env)
            && matches!(
                event.kind.as_str(),
                "invoice.finalized" | "invoice.paid" | "invoice.payment_failed" | "invoice.voided"
            )
        {
            let object = &event.data.object;
            if object["livemode"].as_bool() != Some(false) {
                return self.error("test_mode_required", 400);
            }
            // Standalone invoices have no subscription in the pinned Stripe version.
            if !object["subscription"].is_null() {
                let (Some(subscription), Some(invoice)) = (
                    object["subscription"]
                        .as_str()
                        .filter(|id| stripe::stripe_id(id, "sub_")),
                    object["id"]
                        .as_str()
                        .filter(|id| stripe::stripe_id(id, "in_")),
                ) else {
                    return self.error("invalid_invoice_event", 400);
                };
                self.audit_delivery(&event, subscription, invoice).await?;
            }
            return Response::ok("received");
        }
        if event.kind == "checkout.session.completed" {
            let object = &event.data.object;
            if let Some(id) = object["client_reference_id"].as_str() {
                if let Some(checkout) = self.db.checkout(id, &self.issuer).await? {
                    let Ok(session) = Session::deserialize(object) else {
                        return self.error("invalid_event", 400);
                    };
                    let subscription = session
                        .subscription
                        .as_deref()
                        .filter(|id| stripe::stripe_id(id, "sub_"));
                    if let Some(subscription) = subscription {
                        if session.matches(&checkout)
                            && session.status == "complete"
                            && session.payment_status == "paid"
                        {
                            if !self
                                .db
                                .fulfill(&checkout.id, &session.id, subscription)
                                .await?
                            {
                                return self.error("checkout_conflict", 409);
                            }
                            self.count_once(Metric::UpgradeCompleted, &checkout.id)
                                .await;
                            self.audit_delivery(&event, subscription, &session.id)
                                .await?;
                            self.reconcile(subscription, Some(&event.id), &self.catalog()?)
                                .await?;
                            // A checkout paid after the member closed the account
                            // must not renew. Stripe retries the event if this fails.
                            if self.db.closing_checkout(&checkout.id).await? {
                                self.stripe.end_renewal(subscription).await?;
                            }
                            return Response::ok("received");
                        }
                    }
                    return self.error("invalid_checkout_event", 400);
                }
            }
        }
        Response::ok("received")
    }

    fn error(&self, code: &str, status: u16) -> Result<Response> {
        api_error(code, status, self.request_id)
    }

    /// The weekly record never changes a billing outcome.
    async fn count_once(&self, metric: Metric, checkout: &str) {
        if let Some(recorder) = weekly::Recorder::new(self.env) {
            let _ = recorder.add_once(metric, "", checkout).await;
        }
    }
}

fn now() -> u64 {
    worker::Date::now().as_millis() / 1000
}

fn unavailable() -> Error {
    Error::RustError("billing unavailable".into())
}

fn api_error(code: &str, status: u16, request_id: &str) -> Result<Response> {
    Ok(
        Response::from_json(&json!({ "error": code, "request_id": request_id }))?
            .with_status(status),
    )
}

#[cfg(test)]
mod tests;
