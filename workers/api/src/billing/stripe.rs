use hmac::{Hmac, Mac};
use serde::Deserialize;
use sha2::Sha256;
use url::{form_urlencoded::Serializer, Url};
use worker::{
    console_error, wasm_bindgen::JsValue, Fetch, Headers, Method, Request, RequestInit,
    RequestRedirect, Result,
};

use super::{unavailable, Checkout};

const API: &str = "https://api.stripe.com/v1";
pub(super) const VERSION: &str = "2025-02-24.acacia";
const SIGNATURE_WINDOW_SECONDS: u64 = 300;

pub(super) struct Stripe(pub String);

#[derive(Deserialize)]
pub(super) struct Event {
    #[serde(rename = "type")]
    pub kind: String,
    pub livemode: bool,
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
struct Subscription {
    id: String,
    livemode: bool,
    status: String,
}

pub(super) enum SubscriptionStatus {
    Active,
    Terminal,
    Inactive,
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

    pub async fn subscription_status(&self, id: &str) -> Result<SubscriptionStatus> {
        if !stripe_id(id, "sub_") {
            return Err(unavailable());
        }
        let sub: Subscription = self.request(&format!("/subscriptions/{id}"), None).await?;
        if sub.id != id || sub.livemode {
            return Err(unavailable());
        }
        Ok(match sub.status.as_str() {
            "active" => SubscriptionStatus::Active,
            "canceled" | "incomplete_expired" => SubscriptionStatus::Terminal,
            _ => SubscriptionStatus::Inactive,
        })
    }

    async fn request<T: serde::de::DeserializeOwned>(
        &self,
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
        if let Some((form, idempotency_key)) = form {
            headers.set("Content-Type", "application/x-www-form-urlencoded")?;
            headers.set("Idempotency-Key", idempotency_key)?;
            init.with_method(Method::Post)
                .with_body(Some(JsValue::from_str(form)));
        }
        init.with_headers(headers);
        let request = Request::new_with_init(&format!("{API}{path}"), &init)?;
        let mut response = Fetch::Request(request).send().await.inspect_err(|_| {
            console_error!("Stripe billing API connection failed");
        })?;
        if !(200..300).contains(&response.status_code()) {
            console_error!(
                "Stripe billing API returned HTTP {}",
                response.status_code()
            );
            return Err(unavailable());
        }
        response.json().await.inspect_err(|_| {
            console_error!("Stripe billing API response could not be decoded");
        })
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
