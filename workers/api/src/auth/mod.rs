mod browser;
mod closures;
mod export;
mod mail;
mod oidc;
mod passkeys;
mod protocol;
mod sessions;
mod store;
mod suite;

use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use futures_util::StreamExt;
use serde_json::json;
use suite_core::edge_security::rate_limit_key;
use url::Url;
use worker::{Context, Env, Error, Method, Request, Response, Result};

use crate::weekly;
use protocol::{digest, token_shape, Client, Params, Signing};
use store::{Store, SESSION_TTL};
use suite_core::weekly::Metric;

const FLOW_COOKIE: &str = "__Host-signin";
const SESSION_COOKIE: &str = "__Host-session";

struct Settings {
    issuer: String,
    origin: Url,
    name: String,
    rum: String,
    sender: String,
    invites: Invites,
    clients: Vec<Client>,
    signing: Signing,
}

impl Settings {
    fn load(env: &Env) -> Result<Self> {
        let issuer = env.var("AUTH_ISSUER")?.to_string();
        let origin = protocol::issuer(&issuer).ok_or_else(config_error)?;
        let mut clients =
            serde_json::from_str::<Vec<Client>>(&env.var("OIDC_CLIENTS")?.to_string())?;
        if !mail::enabled(env) {
            clients.retain(|client| client.id != mail::CLIENT_ID);
        } else if !clients
            .iter()
            .any(|client| client.id == mail::CLIENT_ID && !client.allow_refresh)
            || env.service("MAIL_LOGOUT").is_err()
        {
            return Err(config_error());
        }
        if !protocol::valid_clients(&clients) {
            return Err(config_error());
        }
        let signing = Signing::from_secret(&env.secret("OIDC_SIGNING_KEY")?.to_string())
            .ok_or_else(config_error)?;
        let name = env.var("APP_NAME")?.to_string();
        let rum = env.var("CF_RUM_TOKEN")?.to_string();
        if !protocol::bounded(&name)
            || rum.len() != 32
            || !rum.bytes().all(|b| b.is_ascii_hexdigit())
        {
            return Err(config_error());
        }
        let sender = email(&env.var("AUTH_EMAIL_FROM")?.to_string()).ok_or_else(config_error)?;
        // Sign-up is closed unless `SIGNUP_OPEN` is exactly "true". While closed,
        // only invited addresses (the staging recipient and the allowlist secret)
        // can receive a link or redeem one.
        let invites = Invites::parse(
            env.var("AUTH_STAGING_RECIPIENT")
                .ok()
                .map(|v| v.to_string())
                .as_deref(),
            env.secret("AUTH_INVITE_ALLOWLIST")
                .ok()
                .map(|v| v.to_string())
                .as_deref(),
            env.var("SIGNUP_OPEN")
                .is_ok_and(|v| v.to_string() == "true"),
        )
        .ok_or_else(config_error)?;
        Ok(Self {
            issuer,
            origin,
            name,
            rum,
            sender,
            invites,
            clients,
            signing,
        })
    }

    fn client(&self, id: &str) -> Option<&Client> {
        self.clients.iter().find(|client| client.id == id)
    }

    fn rp_id(&self) -> &str {
        self.origin.host_str().expect("validated issuer hostname")
    }
}

/// Who may start or finish an email sign-in. Closed unless `open` is set.
struct Invites {
    open: bool,
    addresses: Vec<String>,
}

impl Invites {
    fn parse(staging: Option<&str>, allowlist: Option<&str>, open: bool) -> Option<Self> {
        let mut addresses = Vec::new();
        let entries = staging
            .into_iter()
            .chain(allowlist.into_iter().flat_map(|list| {
                list.split(|c: char| c == ',' || c.is_whitespace())
                    .filter(|entry| !entry.is_empty())
            }))
            .filter(|entry| !entry.trim().is_empty());
        for entry in entries {
            addresses.push(email(entry)?);
        }
        Some(Self { open, addresses })
    }

    fn allows(&self, address: &str) -> bool {
        self.open || self.addresses.iter().any(|invited| invited == address)
    }
}

struct Auth<'a> {
    env: &'a Env,
    ctx: &'a Context,
    settings: Settings,
    db: Store,
    request_id: &'a str,
    /// The sign-in step this request belongs to, shown on every failure page.
    step: &'static str,
}

pub(super) async fn serve(
    req: Request,
    env: &Env,
    ctx: &Context,
    request_id: &str,
) -> Result<Response> {
    let path = req.path();
    if !env
        .var("AUTH_ENABLED")
        .is_ok_and(|var| var.to_string() == "true")
    {
        return plain_error("Page not found.", 404, request_id);
    }

    let step = step_for(&path);
    let json = json_endpoint(&req.method(), &path) || machine_endpoint(&path);
    let result = async {
        let auth = Auth {
            env,
            ctx,
            settings: Settings::load(env)?,
            db: Store(env.d1("ACCOUNTS_DB")?),
            request_id,
            step,
        };
        auth.route(req, &path).await
    }
    .await;
    match result {
        Ok(response) => Ok(response),
        Err(_) if json => Ok(Response::from_json(&json!({
            "error": "service_unavailable", "request_id": request_id
        }))?
        .with_status(503)),
        Err(_) => browser::unavailable_page(env, step, request_id),
    }
}

/// Names the sign-in step a path belongs to, so a failure says where it happened.
fn step_for(path: &str) -> &'static str {
    match path {
        "/signin" | "/authorize" => "Start sign-in",
        "/signin/email" => "Email a sign-in link",
        "/signin/confirm" => "Confirm sign-in link",
        "/signin/continue" => "Continue to the app",
        "/logout" => "Sign out",
        _ if path.starts_with("/passkeys/register/") => "Add a passkey",
        _ if path.starts_with("/passkeys/") => "Sign in with a passkey",
        _ => "Your account",
    }
}

/// Endpoints read by other programs, which expect JSON rather than a page.
fn machine_endpoint(path: &str) -> bool {
    path.starts_with("/api/")
        || path.starts_with("/.well-known/")
        || matches!(path, "/userinfo" | "/jwks.json")
}

/// The endpoints the account page script calls with `fetch` and reads as JSON.
fn json_endpoint(method: &Method, path: &str) -> bool {
    *method == Method::Post
        && (path == "/signin/confirm" || path == "/token" || path.starts_with("/passkeys/"))
}

pub(super) async fn prune(env: &Env) -> Result<()> {
    let export_cleanup = export::prune_limits(env).await;
    let enabled = env
        .var("AUTH_ENABLED")
        .is_ok_and(|var| var.to_string() == "true");
    let database = env.d1("ACCOUNTS_DB");
    if enabled || database.is_ok() {
        let db = Store(database?);
        db.prune().await?;
        if enabled && mail::enabled(env) {
            let settings = Settings::load(env)?;
            // Each batch has its own delivery timeout. Stop claiming work after 20 seconds.
            let deadline = now() + 20;
            while now() < deadline {
                if !mail::deliver(&settings.issuer, &settings.signing, &db, true).await? {
                    break;
                }
            }
        }
    }
    export_cleanup
}

impl Auth<'_> {
    async fn route(&self, mut req: Request, path: &str) -> Result<Response> {
        if req.url()?.origin() != self.settings.origin.origin() {
            return plain_error("Page not found.", 404, self.request_id);
        }
        let method = req.method();
        if matches!((&method, path), (Method::Get | Method::Post, export::PATH)) {
            return self.account_export(&mut req).await.or_else(|_| {
                self.page_error(
                    "The export is temporarily unavailable. Try again shortly.",
                    503,
                )
            });
        }
        if matches!(
            (&method, path),
            (Method::Get, suite::APPS | suite::PLAN) | (Method::Post, suite::MANAGE | suite::PLAN)
        ) {
            return self.suite_route(&mut req, path).await;
        }
        if method == Method::Post
            && !matches!(
                path,
                "/token"
                    | "/userinfo"
                    | "/api/account-closures"
                    | "/api/account-closures/ack"
                    | "/api/v1/account-closures/ack"
            )
            && req.headers().get("origin")?.as_deref() != Some(&self.settings.issuer)
        {
            return self.api_error("invalid_origin", 403);
        }
        let ip = req.headers().get("CF-Connecting-IP")?;
        if let Some(scope) = auth_rate_scope(&method, path, ip.as_deref()) {
            let key = rate_limit_key(scope, ip.as_deref());
            if !self
                .env
                .rate_limiter("AUTH_RATE")?
                .limit(key)
                .await?
                .success
            {
                let mut response = if json_endpoint(&method, path) {
                    self.api_error("rate_limited", 429)?
                } else {
                    self.page_error("Too many requests. Try again in a minute.", 429)?
                };
                response.headers_mut().set("Retry-After", "60")?;
                return Ok(response);
            }
        }

        match (method, path) {
            (Method::Get, "/.well-known/openid-configuration") => {
                Response::from_json(&protocol::discovery(
                    &self.settings.issuer,
                    self.settings
                        .clients
                        .iter()
                        .any(|client| client.allow_refresh),
                    self.settings.client(mail::CLIENT_ID).is_some(),
                ))
            }
            (Method::Get, "/jwks.json") => Response::from_json(&self.settings.signing.jwks()),
            (Method::Get, "/authorize") => self.authorize(&req).await,
            (Method::Post, "/token") => self.token(&mut req).await,
            (Method::Get | Method::Post, "/userinfo") => self.userinfo(&req).await,
            (Method::Get, "/api/sessions" | "/account/sessions") => {
                self.sessions(&req, path == "/account/sessions").await
            }
            (Method::Post, "/api/sessions/revoke" | "/account/sessions/revoke") => {
                self.revoke_sessions(&mut req, path.starts_with("/account/"), false)
                    .await
            }
            (Method::Post, "/api/sessions/revoke-all" | "/account/sessions/revoke-all") => {
                self.revoke_sessions(&mut req, path.starts_with("/account/"), true)
                    .await
            }
            (Method::Post, "/api/account-closures") => self.publish_closure(&mut req).await,
            (Method::Get, "/api/account-closures") => self.pending_closures(&req).await,
            (Method::Post, "/api/account-closures/ack") => self.ack_closure(&mut req).await,
            (Method::Get, "/api/v1/account-session") => self.app_session(&req).await,
            (Method::Get, "/api/v1/account-closures") => self.app_closures(&req).await,
            (Method::Post, "/api/v1/account-closures/ack") => self.ack_app_closure(&mut req).await,
            (Method::Get, "/account/close") => self.close_account(&mut req, false).await,
            (Method::Post, "/account/close") => self.close_account(&mut req, true).await,
            (Method::Get, "/") => self.account(&req).await,
            (Method::Get, "/signin") => self.signin(&req).await,
            (Method::Post, "/signin/email") => self.send_magic_link(&mut req).await,
            (Method::Get, "/signin/confirm") => self.confirm_page(),
            (Method::Post, "/signin/confirm") => {
                let result = self.redeem_magic_link(&mut req).await;
                self.count_signin(&result);
                result
            }
            (Method::Post, "/signin/continue") => self.continue_signin(&req).await,
            (Method::Get, "/logout") => self.logout_page(&req).await,
            (Method::Post, "/logout") => self.logout(&mut req).await,
            (Method::Get, "/account.css") => {
                let mut response = Response::ok(include_str!("account.css"))?;
                response
                    .headers_mut()
                    .set("Content-Type", "text/css; charset=utf-8")?;
                Ok(response)
            }
            (Method::Get, "/account.js") => {
                let mut response = Response::ok(include_str!("account.js"))?;
                response
                    .headers_mut()
                    .set("Content-Type", "text/javascript; charset=utf-8")?;
                Ok(response)
            }
            (Method::Post, "/passkeys/register/options") => self.registration_options(&req).await,
            (Method::Post, "/passkeys/register/verify") => self.register(&mut req).await,
            (Method::Post, "/passkeys/authenticate/options") => {
                self.authentication_options(&req).await
            }
            (Method::Post, "/passkeys/authenticate/verify") => {
                let result = self.authenticate(&mut req).await;
                self.count_signin(&result);
                result
            }
            _ => self.page_error("Page not found.", 404),
        }
    }

    /// Count the outcome of a sign-in attempt that reached verification.
    /// Rate-limited requests never get this far.
    fn count_signin(&self, result: &Result<Response>) {
        let metric = match result {
            Ok(response) if response.status_code() == 200 => Metric::SigninSucceeded,
            _ => Metric::SigninFailed,
        };
        if let Some(recorder) = weekly::Recorder::new(self.env) {
            recorder.spawn(self.ctx, metric, String::new());
        }
    }

    fn redirect(&self, path: &str) -> Result<Response> {
        redirect_to(self.settings.origin.join(path)?)
    }

    fn api_error(&self, error: &str, status: u16) -> Result<Response> {
        Ok(Response::from_json(&json!({
            "error": error, "request_id": self.request_id
        }))?
        .with_status(status))
    }

    async fn signed_in(&self, req: &Request, sub: &str, flow_hash: &str) -> Result<Response> {
        let old = cookie_hash(req, SESSION_COOKIE)?;
        let agent = req.headers().get("user-agent")?.unwrap_or_default();
        let device = sessions::device_label(&agent);
        let Some(token) = self
            .db
            .start_session(sub, old.as_deref(), flow_hash, &device)
            .await?
        else {
            return self.api_error("expired_signin", 400);
        };
        self.schedule_mail_logout();
        let mut response = Response::from_json(&json!({ "next": "/" }))?;
        set_cookie(&mut response, SESSION_COOKIE, &token, SESSION_TTL)?;
        Ok(response)
    }
}

fn auth_rate_scope(
    method: &Method,
    path: &str,
    connecting_ip: Option<&str>,
) -> Option<&'static str> {
    // Cloudflare uses one address for all cross-zone Worker subrequests. Grant
    // validation still applies to token exchanges from this shared address.
    const SHARED_WORKERS_IP: &str = "2a06:98c0:3600::103";
    match (method, path) {
        (Method::Post, "/token") if connecting_ip != Some(SHARED_WORKERS_IP) => Some("token"),
        (Method::Post, "/signin/email" | "/signin/confirm") => Some("magic-link"),
        (Method::Get, "/authorize" | "/signin" | "/signin/confirm")
        | (Method::Post, "/signin/continue") => Some("signin"),
        (Method::Post, path) if path.starts_with("/passkeys/") => Some("signin"),
        _ => None,
    }
}

pub(super) fn random_token() -> Result<String> {
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes).map_err(|_| Error::RustError("randomness unavailable".into()))?;
    Ok(URL_SAFE_NO_PAD.encode(bytes))
}

fn now() -> u64 {
    worker::Date::now().as_millis() / 1000
}

pub(super) fn account_issuer(env: &Env) -> Result<Option<Url>> {
    if !env
        .var("AUTH_ENABLED")
        .is_ok_and(|value| value.to_string() == "true")
    {
        return Ok(None);
    }
    let issuer = env.var("AUTH_ISSUER")?.to_string();
    protocol::issuer(&issuer).map(Some).ok_or_else(config_error)
}

pub(super) async fn bearer_subject(req: &Request, env: &Env) -> Result<Option<String>> {
    match bearer_token(req)? {
        Some(token) => Store(env.d1("ACCOUNTS_DB")?).userinfo(&token).await,
        None => Ok(None),
    }
}

fn bearer_token(req: &Request) -> Result<Option<String>> {
    let Some(header) = req.headers().get("authorization")? else {
        return Ok(None);
    };
    match header.split_once(' ') {
        Some((scheme, token)) if scheme.eq_ignore_ascii_case("Bearer") && token_shape(token) => {
            Ok(Some(token.into()))
        }
        _ => Ok(None),
    }
}

fn cookie_hash(req: &Request, name: &str) -> Result<Option<String>> {
    let Some(cookies) = req.headers().get("cookie")? else {
        return Ok(None);
    };
    let mut matching = cookies.split(';').filter_map(|cookie| {
        let (key, value) = cookie.trim().split_once('=')?;
        (key == name).then_some(value)
    });
    let token = matching.next().filter(|value| token_shape(value));
    Ok(token.filter(|_| matching.next().is_none()).map(digest))
}

fn set_cookie(response: &mut Response, name: &str, token: &str, age: u64) -> Result<()> {
    response.headers_mut().append(
        "Set-Cookie",
        &format!("{name}={token}; Path=/; Max-Age={age}; Secure; HttpOnly; SameSite=Lax"),
    )
}

fn redirect_to(url: Url) -> Result<Response> {
    // Construct the response ourselves so its headers stay mutable for cookies.
    let mut response = Response::empty()?.with_status(303);
    response.headers_mut().set("Location", url.as_str())?;
    Ok(response)
}

fn plain_error(message: &str, status: u16, request_id: &str) -> Result<Response> {
    Ok(Response::ok(format!("{message}\nRequest ID {request_id}"))?.with_status(status))
}

pub(super) async fn read_body(
    req: &mut Request,
    mime: &str,
    limit: usize,
) -> Result<Option<String>> {
    let content_type = req.headers().get("content-type")?;
    if content_type
        .as_deref()
        .and_then(|value| value.split(';').next())
        .map(str::trim)
        != Some(mime)
    {
        return Ok(None);
    }
    let mut stream = req.stream()?;
    let mut bytes = Vec::new();
    while let Some(chunk) = stream.next().await {
        let chunk = chunk?;
        if chunk.len() > limit - bytes.len() {
            return Ok(None);
        }
        bytes.extend(chunk);
    }
    Ok(String::from_utf8(bytes).ok())
}

async fn form(req: &mut Request) -> Result<Option<Params>> {
    Ok(read_body(req, "application/x-www-form-urlencoded", 8192)
        .await?
        .and_then(|body| protocol::parameters(&body)))
}

fn email(value: &str) -> Option<String> {
    let address = value.trim();
    let (local, domain) = address.split_once('@')?;
    if address.len() > 254
        || local.is_empty()
        || local.len() > 64
        || local.starts_with('.')
        || local.ends_with('.')
        || local.contains("..")
        || !local
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b".!#$%&'*+-/=?^_`{|}~".contains(&b))
        || !domain.contains('.')
        || !domain.split('.').all(|label| {
            !label.is_empty()
                && label.len() <= 63
                && !label.starts_with('-')
                && !label.ends_with('-')
                && label
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        })
    {
        return None;
    }
    Some(format!("{local}@{}", domain.to_ascii_lowercase()))
}

fn config_error() -> Error {
    Error::RustError("invalid auth configuration".into())
}

#[cfg(test)]
mod edge_tests {
    use super::*;

    #[test]
    fn every_sign_in_path_names_its_step_and_fetch_endpoints_answer_in_json() {
        assert_eq!(step_for("/signin/confirm"), "Confirm sign-in link");
        assert_eq!(
            step_for("/passkeys/authenticate/verify"),
            "Sign in with a passkey"
        );
        assert_eq!(step_for("/passkeys/register/options"), "Add a passkey");
        assert_eq!(step_for("/authorize"), "Start sign-in");
        assert_eq!(step_for("/elsewhere"), "Your account");
        for path in [
            "/api/v1/account-session",
            "/userinfo",
            "/jwks.json",
            "/.well-known/openid-configuration",
        ] {
            assert!(machine_endpoint(path), "{path}");
        }
        assert!(!machine_endpoint("/signin") && !machine_endpoint("/account/sessions"));
        for (method, path, json) in [
            (Method::Post, "/signin/confirm", true),
            (Method::Post, "/passkeys/authenticate/options", true),
            (Method::Post, "/token", true),
            (Method::Post, "/signin/email", false),
            (Method::Get, "/signin/confirm", false),
            (Method::Get, "/signin", false),
        ] {
            assert_eq!(json_endpoint(&method, path), json, "{method:?} {path}");
        }
    }

    #[test]
    fn sign_up_is_closed_unless_explicitly_opened() {
        let closed = Invites::parse(
            Some("fixture@EXAMPLE.test"),
            Some("owner@example.test, tester@example.test\nsecond@example.test"),
            false,
        )
        .unwrap();
        for invited in [
            "fixture@example.test",
            "owner@example.test",
            "tester@example.test",
            "second@example.test",
        ] {
            assert!(closed.allows(invited), "{invited}");
        }
        for stranger in ["stranger@example.test", "owner@example.test.evil", ""] {
            assert!(!closed.allows(stranger), "{stranger}");
        }
        // No configuration at all is closed, not open.
        assert!(!Invites::parse(None, None, false)
            .unwrap()
            .allows("owner@example.test"));
        assert!(Invites::parse(None, None, true)
            .unwrap()
            .allows("anyone@example.test"));
        // A malformed entry is a configuration error, never a silent skip.
        assert!(Invites::parse(None, Some("owner@example.test,not-an-email"), false).is_none());
    }

    #[test]
    fn rate_limit_covers_signin_and_magic_link_operations() {
        for (method, path, scope) in [
            (Method::Get, "/authorize", Some("signin")),
            (Method::Get, "/signin", Some("signin")),
            (Method::Post, "/signin/email", Some("magic-link")),
            (Method::Get, "/signin/confirm", Some("signin")),
            (Method::Post, "/signin/confirm", Some("magic-link")),
            (Method::Post, "/signin/continue", Some("signin")),
            (
                Method::Post,
                "/passkeys/authenticate/verify",
                Some("signin"),
            ),
            (Method::Post, "/token", Some("token")),
            (Method::Get, "/jwks.json", None),
            (Method::Get, "/account.js", None),
            (Method::Get, "/signin/email", None),
        ] {
            assert_eq!(
                auth_rate_scope(&method, path, Some("192.0.2.1")),
                scope,
                "{method:?} {path}"
            );
        }
        assert_eq!(
            auth_rate_scope(&Method::Post, "/token", Some("2a06:98c0:3600::103")),
            None
        );
        assert_eq!(
            auth_rate_scope(&Method::Post, "/token", None),
            Some("token")
        );
    }
}
