use std::cell::Cell;

use futures_util::stream::{self, StreamExt, TryStreamExt};
use p256::elliptic_curve::subtle::ConstantTimeEq;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use worker::{
    js_sys::{futures::JsFuture, Promise, JSON},
    wasm_bindgen::{prelude::wasm_bindgen, JsCast, JsValue},
    Env, Result,
};

use super::protocol::{digest, token_shape, Signing};
use super::sessions::valid_session_id;
use super::store::{epoch, Store};
use super::{email, now, Auth, Settings};

pub(super) const CLIENT_ID: &str = "mail";
pub(super) const SCOPE: &str = "openid email";
const LOGOUT_EVENT: &str = "http://schemas.openid.net/event/backchannel-logout";

#[wasm_bindgen(inline_js = "
import { env } from 'cloudflare:workers';

export function workerEnv() {
    return env;
}

export async function postMailLogout(token) {
    const response = await env.MAIL_LOGOUT.fetch('https://mail-logout.invalid/oidc/backchannel-logout', {
        method: 'POST',
        body: new URLSearchParams({ logout_token: token }),
        redirect: 'manual',
        signal: AbortSignal.timeout(3000),
    });
    await response.body?.cancel();
    return response.ok;
}
")]
extern "C" {
    #[wasm_bindgen(js_name = workerEnv)]
    fn worker_env() -> Env;

    #[wasm_bindgen(catch, js_name = postMailLogout)]
    fn post_mail_logout(token: &str) -> std::result::Result<Promise, JsValue>;
}

pub(super) fn enabled(env: &Env) -> bool {
    ["AUTH_ENABLED", "MAIL_OIDC_ENABLED"]
        .iter()
        .all(|flag| env.var(flag).is_ok_and(|value| value.to_string() == "true"))
}

#[derive(Deserialize, Serialize)]
pub(super) struct MailSession {
    pub sid: String,
    pub sub: String,
    pub auth_time: u64,
    pub expires_at: u64,
    pub email: String,
    pub email_version: u64,
    pub credential_epoch: u64,
}

impl MailSession {
    pub(super) fn email_claims(&self) -> Value {
        json!({
            "sub": self.sub, "email": self.email, "email_verified": true,
            "email_version": self.email_version,
        })
    }
}

// worker-build exposes this on the default WorkerEntrypoint for service bindings.
#[wasm_bindgen(js_name = checkMailSession)]
pub async fn check_mail_session(sid: String, sub: String) -> std::result::Result<JsValue, JsValue> {
    let env = worker_env();
    if !enabled(&env) || !valid_session_id(&sid) || !token_shape(&sub) {
        return Ok(JsValue::NULL);
    }
    async {
        let settings = Settings::load(&env)?;
        let profile: Option<MailSession> = Store(env.d1("ACCOUNTS_DB")?)
            .row(
                "SELECT * FROM mail_session_profiles WHERE sid = ? AND sub = ? AND expires_at > ?",
                &[sid.into(), sub.into(), epoch(now())],
            )
            .await?;
        let Some(profile) = profile else {
            return Ok(JsValue::NULL);
        };
        let mut body = serde_json::to_value(profile)?;
        body["iss"] = json!(settings.issuer);
        body["email_verified"] = json!(true);
        Ok::<_, worker::Error>(JSON::parse(&body.to_string())?)
    }
    .await
    .map_err(rpc_error)
}

#[wasm_bindgen(js_name = recordVerifiedEmail)]
pub async fn record_verified_email(
    key: String,
    sub: String,
    address: String,
    expected_version: f64,
) -> std::result::Result<bool, JsValue> {
    let env = worker_env();
    if !enabled(&env)
        || !token_shape(&sub)
        || !token_shape(&key)
        || !(1.0..=f64::from(u32::MAX)).contains(&expected_version)
        || expected_version.fract() != 0.0
    {
        return Ok(false);
    }
    let Ok(updater_key) = env.secret("ACCOUNT_EMAIL_UPDATER_KEY") else {
        return Ok(false);
    };
    if !bool::from(key.as_bytes().ct_eq(updater_key.to_string().as_bytes())) {
        return Ok(false);
    }
    let Some(address) = email(&address) else {
        return Ok(false);
    };
    async {
        let version = expected_version as u64;
        let updated = Store(env.d1("ACCOUNTS_DB")?)
            .scalar::<String>(
                "WITH profile AS MATERIALIZED (
                    SELECT COALESCE(v.email_version, 1) AS version
                    FROM accounts a LEFT JOIN account_profile_versions v USING (sub) WHERE a.sub = ?
                 )
                 UPDATE OR IGNORE accounts SET email = ? WHERE sub = ?
                   AND NOT EXISTS (SELECT 1 FROM account_closures c WHERE c.sub = accounts.sub)
                   AND EXISTS (SELECT 1 FROM profile WHERE version = ? OR (version = ? AND email = ?))
                 RETURNING sub",
                &[
                    sub.as_str().into(), address.as_str().into(), sub.into(),
                    epoch(version), epoch(version + 1), address.into(),
                ],
                "sub",
            )
            .await?;
        Ok(updated.is_some())
    }
    .await
    .map_err(rpc_error)
}

fn rpc_error(_: worker::Error) -> JsValue {
    let message = match crate::request_id() {
        Ok(request_id) => format!("Account service unavailable. Request ID {request_id}"),
        Err(_) => "Account service unavailable. Request ID unavailable.".to_owned(),
    };
    JsValue::from_str(&message)
}

impl Auth<'_> {
    pub(super) async fn mail_userinfo(&self, token: &str) -> Result<Option<MailSession>> {
        let time = epoch(now());
        self.db
            .row(
                "SELECT p.* FROM mail_access_tokens m JOIN access_tokens t USING (token_hash)
             JOIN mail_session_profiles p USING (session_hash)
             WHERE m.token_hash = ? AND t.expires_at > ? AND p.expires_at > ?",
                &[digest(token).into(), time.clone(), time],
            )
            .await
    }

    pub(super) fn schedule_mail_logout(&self) {
        if self.settings.client(CLIENT_ID).is_some() {
            let Ok(database) = self.env.d1("ACCOUNTS_DB") else {
                return;
            };
            let db = Store(database);
            let issuer = self.settings.issuer.clone();
            let signing = self.settings.signing.clone();
            let ctx: &JsValue = self.ctx.as_ref().as_ref();
            let ctx = ctx.clone();
            let request_id = self.request_id.to_owned();
            self.ctx.wait_until(async move {
                let failed = Cell::new(0);
                let delivery = deliver(&issuer, &signing, &db, false, &failed).await;
                if failed.get() > 0 {
                    if let Ok(log) = crate::log_mail_logout_failures(
                        ctx.unchecked_ref(),
                        &request_id,
                        failed.get(),
                    ) {
                        let _ = JsFuture::from(log).await;
                    }
                }
                if delivery.is_err() {
                    if let Ok(log) = crate::log_request_id(ctx.unchecked_ref(), &request_id, true) {
                        let _ = JsFuture::from(log).await;
                    }
                }
            });
        }
    }
}

#[derive(Deserialize)]
struct LogoutEvent {
    sid: String,
    sub: String,
}

pub(super) async fn retry(env: &Env, db: &Store, failed: &Cell<u32>) -> Result<()> {
    let settings = Settings::load(env)?;
    let deadline = now() + 20;
    while now() < deadline {
        if !deliver(&settings.issuer, &settings.signing, db, true, failed).await? {
            break;
        }
    }
    Ok(())
}

async fn deliver(
    issuer: &str,
    signing: &Signing,
    db: &Store,
    retries: bool,
    failed: &Cell<u32>,
) -> Result<bool> {
    const BATCH_SIZE: u64 = 16;
    let time = now();
    let events = db
        .statement(
            include_str!("claim_logout_events.sql"),
            &[epoch(u64::from(retries)), epoch(BATCH_SIZE)],
        )?
        .all()
        .await?
        .results::<LogoutEvent>()?;
    let full = events.len() as u64 == BATCH_SIZE;
    stream::iter(events)
        .map(Ok::<_, worker::Error>)
        .try_for_each_concurrent(4, |event| async move {
            let token = signing.jwt(
                "logout+jwt",
                &json!({
                    "iss": issuer, "sub": event.sub, "aud": CLIENT_ID, "sid": event.sid,
                    "iat": time, "exp": time + 60, "jti": digest(&format!("logout:{}", event.sid)),
                    "events": { LOGOUT_EVENT: {} },
                }),
            );
            let delivered = match post_mail_logout(&token) {
                Ok(response) => JsFuture::from(response)
                    .await
                    .ok()
                    .and_then(|value| value.as_bool()),
                Err(_) => None,
            };
            if delivered == Some(true) {
                db.statement(
                    "DELETE FROM mail_logout_events WHERE sid = ?",
                    &[event.sid.into()],
                )?
                .run()
                .await?;
            } else {
                failed.set(failed.get() + 1);
            }
            Ok(())
        })
        .await?;
    Ok(full)
}
