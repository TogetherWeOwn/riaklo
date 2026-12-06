use hmac::{Hmac, Mac};
use serde::Deserialize;
use sha2::Sha256;
use url::{form_urlencoded::Serializer, Url};
use worker::{
    wasm_bindgen::JsValue, Fetch, Headers, Method, Request, RequestInit, RequestRedirect, Result,
};

use super::{unavailable, Checkout};

const API: &str = "https://api.stripe.com/v1";
pub(super) const VERSION: &str = "2025-02-24.acacia";
const SIGNATURE_WINDOW_SECONDS: u64 = 300;

pub(super) struct Stripe(pub String);

#[derive(Deserialize)]
pub(super) struct Event {
    pub id: String,
    #[serde(rename = "type")]
    pub kind: String,
    pub livemode: bool,
    pub created: Option<u64>,
    pub data: Envelope,
}

#[derive(Deserialize)]
pub(super) struct Envelope {
    pub object: serde_json::Value,
}

#[derive(Deserialize)]
pub(super) struct Session {
    pub id: String,
    pub client_reference_id: Option<String>,
    pub url: Option<String>,
    pub livemode: bool,
    pub mode: String,
    pub status: String,
    pub payment_status: String,
    pub currency: Option<String>,
    pub amount_total: Option<u64>,
    pub subscription: Option<String>,
}

impl Session {
    pub fn matches(&self, checkout: &Checkout) -> bool {
        !self.livemode
            && self.mode == "subscription"
            && stripe_id(&self.id, "cs_test_")
            && self.client_reference_id.as_deref() == Some(&checkout.id)
            && self.currency.as_deref() == Some("usd")
            && self.amount_total == Some(checkout.monthly_cents)
            && checkout
                .stripe_session
                .as_ref()
                .is_none_or(|id| id == &self.id)
    }

    pub fn open_url(&self) -> Option<Url> {
        let url = Url::parse(self.url.as_deref()?).ok()?;
        (self.status == "open"
            && url.origin().ascii_serialization() == "https://checkout.stripe.com"
            && url.username().is_empty()
            && url.password().is_none()
            && url
                .path_segments()
                .and_then(|mut segments| segments.next_back())
                == Some(self.id.as_str()))
        .then_some(url)
    }
}

#[derive(Deserialize)]
pub(super) struct Subscription {
    pub id: String,
    pub livemode: bool,
    customer: Option<String>,
    status: String,
    latest_invoice: Option<String>,
    items: Items<SubscriptionItem>,
}

/// The parts of an invoice that decide whether its failure is a failed renewal.
#[derive(Deserialize)]
pub(super) struct Invoice {
    id: String,
    livemode: bool,
    subscription: Option<String>,
    billing_reason: Option<String>,
}

impl Invoice {
    fn renews(&self, id: &str, subscription: &str) -> bool {
        self.id == id
            && !self.livemode
            && self.subscription.as_deref() == Some(subscription)
            && self.billing_reason.as_deref() == Some("subscription_cycle")
    }
}

#[derive(Deserialize)]
struct Items<T> {
    data: Vec<T>,
    has_more: bool,
}

impl<T> Items<T> {
    fn one(&self) -> Option<&T> {
        match self.data.as_slice() {
            [item] if !self.has_more => Some(item),
            _ => None,
        }
    }
}

#[derive(Deserialize)]
struct SubscriptionItem {
    quantity: Option<u64>,
    price: Price,
}

#[derive(Deserialize)]
struct CheckoutItem {
    price: Option<Price>,
}

#[derive(Deserialize)]
pub(super) struct Price {
    pub id: String,
    pub lookup_key: Option<String>,
    pub unit_amount: Option<u64>,
    livemode: bool,
    currency: String,
    recurring: Option<Recurring>,
}

#[derive(Deserialize)]
struct Recurring {
    interval: String,
    interval_count: u64,
}

#[derive(Deserialize)]
struct PortalSession {
    url: String,
    livemode: bool,
    customer: String,
}

const PORTAL_ORIGIN: &str = "https://billing.stripe.com";

impl PortalSession {
    fn redirect(self, customer: &str) -> Option<Url> {
        let url = Url::parse(&self.url).ok()?;
        (!self.livemode
            && self.customer == customer
            && url.origin().ascii_serialization() == PORTAL_ORIGIN
            && url.username().is_empty()
            && url.password().is_none()
            && url.path().starts_with("/p/session/"))
        .then_some(url)
    }
}

#[cfg(test)]
mod portal_tests {
    use super::*;

    #[test]
    fn closing_ends_every_subscription_that_could_still_charge() {
        assert_eq!(renewal_action("canceled"), RenewalAction::Skip);
        assert_eq!(renewal_action("incomplete_expired"), RenewalAction::Skip);
        assert_eq!(renewal_action("active"), RenewalAction::EndAtPeriodEnd);
        assert_eq!(renewal_action("trialing"), RenewalAction::EndAtPeriodEnd);
        for status in ["past_due", "unpaid", "incomplete", "paused", "other"] {
            assert_eq!(renewal_action(status), RenewalAction::CancelNow, "{status}");
        }
    }

    #[test]
    fn only_a_test_mode_renewal_of_the_subscription_opens_a_cycle() {
        let invoice = |json: &str| serde_json::from_str::<Invoice>(json).unwrap();
        let renewal = invoice(
            r#"{"id":"in_a","livemode":false,"subscription":"sub_a","billing_reason":"subscription_cycle","lines":{}}"#,
        );
        assert!(renewal.renews("in_a", "sub_a"));
        assert!(!renewal.renews("in_b", "sub_a"));
        assert!(!renewal.renews("in_a", "sub_b"));
        for other in ["subscription_update", "subscription_create", "manual"] {
            let json = format!(
                r#"{{"id":"in_a","livemode":false,"subscription":"sub_a","billing_reason":"{other}"}}"#
            );
            assert!(!invoice(&json).renews("in_a", "sub_a"), "{other}");
        }
        let live = invoice(
            r#"{"id":"in_a","livemode":true,"subscription":"sub_a","billing_reason":"subscription_cycle"}"#,
        );
        assert!(!live.renews("in_a", "sub_a"));
        let bare = invoice(r#"{"id":"in_a","livemode":false}"#);
        assert!(!bare.renews("in_a", "sub_a"));
    }

    #[test]
    fn portal_redirect_requires_the_expected_test_customer_and_stripe_origin() {
        let session = |url: &str, customer: &str, livemode| PortalSession {
            url: url.into(),
            customer: customer.into(),
            livemode,
        };
        let valid = "https://billing.stripe.com/p/session/example";
        assert!(session(valid, "cus_member", false)
            .redirect("cus_member")
            .is_some());
        assert!(session(valid, "cus_member", true)
            .redirect("cus_member")
            .is_none());
        assert!(session(valid, "cus_other", false)
            .redirect("cus_member")
            .is_none());
        assert!(session(
            "https://billing.stripe.com.example.test/p/session/example",
            "cus_member",
            false
        )
        .redirect("cus_member")
        .is_none());
    }
}

#[derive(PartialEq, Eq)]
pub(super) enum SubscriptionStatus {
    Active,
    Terminal,
    Inactive,
}

impl Subscription {
    pub fn status(&self) -> SubscriptionStatus {
        match self.status.as_str() {
            "active" => SubscriptionStatus::Active,
            "canceled" | "incomplete_expired" => SubscriptionStatus::Terminal,
            _ => SubscriptionStatus::Inactive,
        }
    }

    pub fn latest_invoice(&self) -> Option<&str> {
        self.latest_invoice.as_deref()
    }

    pub fn past_due(&self) -> bool {
        self.status == "past_due"
    }

    pub fn active_price(&self) -> Option<&Price> {
        if self.status() != SubscriptionStatus::Active {
            return None;
        }
        let item = self.items.one()?;
        let price = &item.price;
        (item.quantity == Some(1)
            && stripe_id(&price.id, "price_")
            && !price.livemode
            && price.currency == "usd"
            && price.recurring.as_ref().is_some_and(|recurring| {
                recurring.interval == "month" && recurring.interval_count == 1
            }))
        .then_some(price)
    }
}

impl Stripe {
    pub async fn start(&self, issuer: &str, checkout: &Checkout) -> Result<Session> {
        let form = Serializer::new(String::new())
            .append_pair("mode", "subscription")
            .append_pair("adaptive_pricing[enabled]", "false")
            .append_pair("client_reference_id", &checkout.id)
            .append_pair("expires_at", &checkout.expires_at.to_string())
            .append_pair("success_url", &format!("{issuer}/?billing=success"))
            .append_pair("cancel_url", &format!("{issuer}/?billing=cancel"))
            .append_pair("payment_method_types[0]", "card")
            .append_pair("line_items[0][price_data][currency]", "usd")
            .append_pair("line_items[0][price_data][recurring][interval]", "month")
            .append_pair(
                "line_items[0][price_data][product_data][name]",
                checkout.plan.label(),
            )
            .append_pair(
                "line_items[0][price_data][unit_amount]",
                &checkout.monthly_cents.to_string(),
            )
            .append_pair("line_items[0][quantity]", "1")
            .finish();
        self.request("/checkout/sessions", Some((&form, &checkout.id)))
            .await
    }

    pub async fn session(&self, id: &str) -> Result<Session> {
        if !stripe_id(id, "cs_test_") {
            return Err(unavailable());
        }
        let session: Session = self
            .request(&format!("/checkout/sessions/{id}"), None)
            .await?;
        if session.id != id || session.livemode {
            return Err(unavailable());
        }
        Ok(session)
    }

    pub async fn subscription(&self, id: &str) -> Result<Subscription> {
        if !stripe_id(id, "sub_") {
            return Err(unavailable());
        }
        let sub: Subscription = self.request(&format!("/subscriptions/{id}"), None).await?;
        if sub.id != id || sub.livemode {
            return Err(unavailable());
        }
        Ok(sub)
    }

    /// Whether `id` is a renewal invoice of `subscription`. Any other invoice, such as a
    /// failed plan change, never opens a failed-renewal cycle.
    pub async fn is_renewal(&self, id: &str, subscription: &str) -> Result<bool> {
        if !stripe_id(id, "in_") {
            return Ok(false);
        }
        let invoice: Invoice = self.request(&format!("/invoices/{id}"), None).await?;
        Ok(invoice.renews(id, subscription))
    }

    pub async fn portal(
        &self,
        subscription: &str,
        configuration: &str,
        return_url: &Url,
    ) -> Result<Url> {
        let subscription = self.subscription(subscription).await?;
        let customer = subscription
            .customer
            .filter(|id| stripe_id(id, "cus_"))
            .ok_or_else(unavailable)?;
        let form = Serializer::new(String::new())
            .append_pair("customer", &customer)
            .append_pair("configuration", configuration)
            .append_pair("return_url", return_url.as_str())
            .finish();
        let key = crate::auth::random_token()?;
        let portal: PortalSession = self
            .request("/billing_portal/sessions", Some((&form, &key)))
            .await?;
        portal.redirect(&customer).ok_or_else(unavailable)
    }

    /// Stops a subscription from charging again. A paid subscription keeps its
    /// access until the period ends. One that is behind on payment or not yet
    /// active is cancelled now, because Stripe could still collect on retry.
    /// Finished subscriptions are left alone, and repeating the call is harmless.
    pub async fn end_renewal(&self, id: &str) -> Result<()> {
        let subscription = self.subscription(id).await?;
        let path = format!("/subscriptions/{id}");
        match renewal_action(&subscription.status) {
            RenewalAction::Skip => Ok(()),
            RenewalAction::EndAtPeriodEnd => {
                let form = Serializer::new(String::new())
                    .append_pair("cancel_at_period_end", "true")
                    .finish();
                let key = crate::auth::random_token()?;
                let _: serde_json::Value = self.request(&path, Some((&form, &key))).await?;
                Ok(())
            }
            RenewalAction::CancelNow => {
                let _: serde_json::Value = self.request_method(Method::Delete, &path, None).await?;
                Ok(())
            }
        }
    }

    pub async fn checkout_price(&self, id: &str) -> Result<String> {
        if !stripe_id(id, "cs_test_") {
            return Err(unavailable());
        }
        let items: Items<CheckoutItem> = self
            .request(&format!("/checkout/sessions/{id}/line_items?limit=2"), None)
            .await?;
        items
            .one()
            .and_then(|item| item.price.as_ref())
            .filter(|price| !price.livemode && stripe_id(&price.id, "price_"))
            .map(|price| price.id.clone())
            .ok_or_else(unavailable)
    }

    pub(super) async fn request<T: serde::de::DeserializeOwned>(
        &self,
        path: &str,
        form: Option<(&str, &str)>,
    ) -> Result<T> {
        self.request_method(Method::Get, path, form).await
    }

    async fn request_method<T: serde::de::DeserializeOwned>(
        &self,
        method: Method,
        path: &str,
        form: Option<(&str, &str)>,
    ) -> Result<T> {
        let mut init = RequestInit::new();
        // The Worker compatibility date supports manual redirects. The status
        // check below rejects redirect responses without forwarding credentials.
        init.with_redirect(RequestRedirect::Manual);
        let headers = Headers::new();
        headers.set("Authorization", &format!("Bearer {}", self.0))?;
        headers.set("Stripe-Version", VERSION)?;
        init.with_method(method);
        if let Some((form, idempotency_key)) = form {
            headers.set("Content-Type", "application/x-www-form-urlencoded")?;
            headers.set("Idempotency-Key", idempotency_key)?;
            init.with_method(Method::Post)
                .with_body(Some(JsValue::from_str(form)));
        }
        init.with_headers(headers);
        let request = Request::new_with_init(&format!("{API}{path}"), &init)?;
        let mut response = Fetch::Request(request).send().await?;
        if !(200..300).contains(&response.status_code()) {
            return Err(unavailable());
        }
        response.json().await
    }
}

#[derive(Debug, PartialEq)]
enum RenewalAction {
    Skip,
    EndAtPeriodEnd,
    CancelNow,
}

fn renewal_action(status: &str) -> RenewalAction {
    match status {
        "canceled" | "incomplete_expired" => RenewalAction::Skip,
        "active" | "trialing" => RenewalAction::EndAtPeriodEnd,
        // Past due, unpaid, incomplete and paused subscriptions can still be
        // collected on retry, so they end now.
        _ => RenewalAction::CancelNow,
    }
}

pub(super) fn stripe_id(value: &str, prefix: &str) -> bool {
    value.strip_prefix(prefix).is_some_and(|suffix| {
        !suffix.is_empty()
            && suffix.len() <= 240
            && suffix.bytes().all(|byte| byte.is_ascii_alphanumeric())
    })
}

pub(super) fn valid_signature(secret: &str, header: &str, body: &[u8], now: u64) -> bool {
    if header.len() > 4096 {
        return false;
    }
    let parts = || {
        header
            .split(',')
            .filter_map(|part| part.trim().split_once('='))
    };
    let mut timestamps = parts().filter_map(|(key, value)| (key == "t").then_some(value));
    let Some(timestamp) = timestamps.next() else {
        return false;
    };
    if timestamps.next().is_some()
        || !timestamp
            .parse::<u64>()
            .is_ok_and(|at| at.abs_diff(now) <= SIGNATURE_WINDOW_SECONDS)
    {
        return false;
    }
    let mut mac =
        Hmac::<Sha256>::new_from_slice(secret.as_bytes()).expect("HMAC accepts any key size");
    mac.update(timestamp.as_bytes());
    mac.update(b".");
    mac.update(body);
    parts().any(|(key, value)| {
        let mut signature = [0; 32];
        key == "v1"
            && hex::decode_to_slice(value, &mut signature).is_ok()
            && mac.clone().verify_slice(&signature).is_ok()
    })
}
