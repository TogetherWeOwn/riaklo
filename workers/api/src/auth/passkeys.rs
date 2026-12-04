use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use serde::Deserialize;
use serde_json::{json, Value};
use wasm_bindgen::prelude::*;
use worker::{Request, Response, Result};

use super::protocol::token_shape;
use super::store::{Credential, Session};
use super::{cookie_hash, now, read_body, Auth, FLOW_COOKIE, SESSION_COOKIE};

const ENROLLMENT_WINDOW: u64 = 10 * 60;

#[wasm_bindgen(module = "/src/auth/webauthn.mjs")]
extern "C" {
    #[wasm_bindgen(catch, js_name = registrationOptions)]
    async fn registration_options(
        rp: &str,
        name: &str,
        sub: &str,
        email: &str,
        ids: &str,
    ) -> std::result::Result<JsValue, JsValue>;

    #[wasm_bindgen(catch, js_name = authenticationOptions)]
    async fn authentication_options(rp: &str) -> std::result::Result<JsValue, JsValue>;

    #[wasm_bindgen(catch, js_name = verifyRegistration)]
    async fn verify_registration(
        origin: &str,
        rp: &str,
        challenge: &str,
        credential: &str,
    ) -> std::result::Result<JsValue, JsValue>;

    #[wasm_bindgen(catch, js_name = verifyAuthentication)]
    async fn verify_authentication(
        origin: &str,
        rp: &str,
        challenge: &str,
        credential: &str,
        id: &str,
        key: &str,
        counter: u32,
    ) -> std::result::Result<JsValue, JsValue>;
}

#[derive(Deserialize)]
struct Verification {
    challenge: String,
    credential: Value,
}

impl Auth<'_> {
    async fn enrollment_session(&self, req: &Request) -> Result<Option<(String, Session)>> {
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return Ok(None);
        };
        let session = self.db.session(&hash).await?;
        Ok(session
            .filter(|value| now().saturating_sub(value.auth_time) < ENROLLMENT_WINDOW)
            .map(|session| (hash, session)))
    }

    pub(super) async fn registration_options(&self, req: &Request) -> Result<Response> {
        let Some((hash, session)) = self.enrollment_session(req).await? else {
            return self.api_error("recent_signin_required", 401);
        };
        let ids = self.db.credential_ids(&session.sub).await?;
        if ids.len() >= 20 {
            return self.api_error("passkey_limit", 409);
        }
        let options: Value = parse_js(
            registration_options(
                self.settings.rp_id(),
                &self.settings.name,
                &session.sub,
                &session.email,
                &serde_json::to_string(&ids)?,
            )
            .await?,
        )?;
        self.db
            .challenge(challenge(&options)?, None, Some(&hash))
            .await?;
        Response::from_json(&options)
    }

    pub(super) async fn register(&self, req: &mut Request) -> Result<Response> {
        let Some((hash, session)) = self.enrollment_session(req).await? else {
            return self.api_error("recent_signin_required", 401);
        };
        let Some(input) = verification(req).await? else {
            return self.api_error("invalid_passkey", 400);
        };
        if !self
            .db
            .consume_challenge(&input.challenge, None, Some(&hash))
            .await?
        {
            return self.api_error("invalid_challenge", 400);
        }
        let result = verify_registration(
            &self.settings.issuer,
            self.settings.rp_id(),
            &input.challenge,
            &input.credential.to_string(),
        )
        .await?;
        if result.is_null() {
            return self.api_error("invalid_passkey", 400);
        }
        let credential: Credential = parse_js(result)?;
        if !self
            .db
            .add_credential(&session.sub, &hash, &credential)
            .await?
        {
            return self.api_error("passkey_unavailable", 409);
        }
        Response::from_json(&json!({ "registered": true }))
    }

    pub(super) async fn authentication_options(&self, req: &Request) -> Result<Response> {
        let Some(hash) = cookie_hash(req, FLOW_COOKIE)? else {
            return self.api_error("expired_signin", 400);
        };
        if !self
            .db
            .flow(&hash)
            .await?
            .is_some_and(|flow| flow.ready_session_hash.is_none())
        {
            return self.api_error("expired_signin", 400);
        }
        let options: Value = parse_js(authentication_options(self.settings.rp_id()).await?)?;
        self.db
            .challenge(challenge(&options)?, Some(&hash), None)
            .await?;
        Response::from_json(&options)
    }

    pub(super) async fn authenticate(&self, req: &mut Request) -> Result<Response> {
        let (Some(hash), Some(input)) = (cookie_hash(req, FLOW_COOKIE)?, verification(req).await?)
        else {
            return self.api_error("invalid_passkey", 400);
        };
        if !self
            .db
            .consume_challenge(&input.challenge, Some(&hash), None)
            .await?
        {
            return self.api_error("invalid_challenge", 400);
        }
        let id = input.credential["id"].as_str().filter(|value| {
            (1..=1400).contains(&value.len()) && URL_SAFE_NO_PAD.decode(value).is_ok()
        });
        let sub = input.credential["response"]["userHandle"]
            .as_str()
            .filter(|value| token_shape(value));
        let (Some(id), Some(sub)) = (id, sub) else {
            return self.api_error("invalid_passkey", 400);
        };
        let Some(credential) = self.db.credential(id, sub).await? else {
            return self.api_error("unknown_passkey", 404);
        };
        let result = verify_authentication(
            &self.settings.issuer,
            self.settings.rp_id(),
            &input.challenge,
            &input.credential.to_string(),
            id,
            &credential.public_key,
            credential.counter,
        )
        .await?;
        let Some(counter) = result
            .as_string()
            .and_then(|value| value.parse::<u32>().ok())
        else {
            return self.api_error("invalid_passkey", 400);
        };
        if !self.db.update_counter(&credential, counter).await? {
            return self.api_error("invalid_passkey", 400);
        }
        self.signed_in(req, sub, &hash).await
    }
}

fn challenge(options: &Value) -> Result<&str> {
    options["challenge"]
        .as_str()
        .filter(|value| token_shape(value))
        .ok_or_else(|| worker::Error::RustError("invalid server WebAuthn challenge".into()))
}

async fn verification(req: &mut Request) -> Result<Option<Verification>> {
    Ok(read_body(req, "application/json", 24 * 1024)
        .await?
        .and_then(|body| serde_json::from_str::<Verification>(&body).ok())
        .filter(|input| token_shape(&input.challenge) && input.credential.is_object()))
}

fn parse_js<T: for<'a> Deserialize<'a>>(value: JsValue) -> Result<T> {
    let json = value
        .as_string()
        .ok_or_else(|| worker::Error::RustError("invalid server WebAuthn result".into()))?;
    Ok(serde_json::from_str(&json)?)
}
