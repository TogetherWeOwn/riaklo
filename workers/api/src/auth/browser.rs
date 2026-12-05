use std::collections::BTreeSet;

use sha2::{Digest, Sha256};
use url::Url;
use worker::{Env, Request, Response, Result, SendEmailBuilder};

use super::protocol::{bounded, callback, parameters, token_shape, Params};
use super::store::FLOW_TTL;
use super::{cookie_hash, email, form, redirect_to, set_cookie, Auth, FLOW_COOKIE, SESSION_COOKIE};

const SIGNIN: &str = r#"
<h1 id="signin-heading">Sign in</h1>
<form action="/signin/email" method="post">
  <label for="email">Email address</label>
  <input id="email" name="email" type="email" autocomplete="username" spellcheck="false"
         required maxlength="254" enterkeyhint="send">
  <button type="submit">Email me a sign-in link</button>
</form>
<button type="button" data-action="authenticate" hidden>Sign in with a passkey</button>
<p role="status" id="status"></p>"#;

impl Auth<'_> {
    pub(super) async fn account(&self, req: &Request) -> Result<Response> {
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return self.redirect("/signin");
        };
        let Some(session) = self.db.session(&hash).await? else {
            return self.redirect("/signin");
        };
        let mut content = format!(
            "<h1>Your account</h1><p>Signed in as {}</p>",
            escape(&session.email),
        );
        if let Some(flow_hash) = cookie_hash(req, FLOW_COOKIE)? {
            if let Some(flow) = self.db.flow(&flow_hash).await? {
                if flow.ready_session_hash.as_deref() == Some(&hash) {
                    if let Some(auth) = flow.authorization {
                        let authorization: super::protocol::Authorization =
                            serde_json::from_str(&auth)?;
                        if let Some(client) = self.settings.client(&authorization.client_id) {
                            content.push_str(&format!(
                                r#"<form method="post" action="/signin/continue">
                                <button type="submit">Continue to {}</button></form>"#,
                                escape(&client.name),
                            ));
                        }
                    }
                }
            }
        }
        content.push_str(
            r#"<button type="button" data-action="register" hidden>Add a passkey</button>
            <p role="status" id="status"></p>"#,
        );
        if self.env.service("ACCOUNT_SHELL").is_ok() {
            content.push_str(r#"<p><a href="/account/sessions">Manage sessions</a></p>"#);
            if crate::billing::suite::issuer(self.env)?.is_some() {
                content.push_str(r#"<nav aria-label="Suite"><a href="/account/apps">Apps</a> <a href="/account/plan">Your plan</a></nav>"#);
            }
        }
        if self.closure_requests_enabled() {
            content.push_str(r#"<p><a href="/account/close">Close your account</a></p>"#);
        }
        if self.export_allowed(&session.sub) {
            content.push_str(r#"<p><a href="/account/export">Content download</a></p>"#);
        }
        content.push_str(r#"<a href="/logout">Sign out</a>"#);
        self.page("Your account", &content)
    }

    pub(super) async fn signin(&self, req: &Request) -> Result<Response> {
        if let Some(hash) = cookie_hash(req, FLOW_COOKIE)? {
            if self
                .db
                .flow(&hash)
                .await?
                .is_some_and(|flow| flow.ready_session_hash.is_none())
            {
                return self.page("Sign in", SIGNIN);
            }
        }
        let flow = self.db.start_flow(None).await?;
        let mut response = self.page("Sign in", SIGNIN)?;
        set_cookie(&mut response, FLOW_COOKIE, &flow, FLOW_TTL)?;
        Ok(response)
    }

    pub(super) async fn send_magic_link(&self, req: &mut Request) -> Result<Response> {
        let address = form(req)
            .await?
            .and_then(|fields| fields.get("email").and_then(|value| email(value)));
        let Some(address) = address else {
            return self.page_error("Enter a valid email address.", 400);
        };
        let Some(flow) = cookie_hash(req, FLOW_COOKIE)? else {
            return self.page_error("This sign-in has expired. Start again.", 400);
        };
        if !self
            .db
            .flow(&flow)
            .await?
            .is_some_and(|flow| flow.ready_session_hash.is_none())
        {
            return self.page_error("This sign-in has expired. Start again.", 400);
        }

        if !self.settings.invites.allows(&address) {
            // No link is created and no account row can exist for this address.
            return self.page_error(
                "Sign-up is closed while the private beta is invite-only. This email address has not been invited.",
                403,
            );
        }
        let Some(token) = self.db.create_magic(&flow, &address).await? else {
            return self.page_error("Too many sign-in emails. Try again in a few minutes.", 429);
        };
        let url = format!("{}/signin/confirm#{token}", self.settings.issuer);
        let name = &self.settings.name;
        let message = SendEmailBuilder::builder(&self.settings.sender, &address, &format!("Sign in to {name}"))
            .text(&format!("Open this link in the same browser to sign in to {name}. It expires in 10 minutes.\n\n{url}\n\nIf you did not request a sign-in link, you can ignore this email."))
            .build();
        self.env
            .send_email("AUTH_EMAIL")?
            .send_with_builder(&message)
            .await?;
        self.page(
            "Check your inbox",
            r#"<h1>Check your inbox</h1>
            <p>We sent a sign-in link to that address. Open it in this browser.</p>
            <a href="/signin">Back to sign in</a>"#,
        )
    }

    pub(super) fn confirm_page(&self) -> Result<Response> {
        let mut terms_url = self.terms_url()?;
        let terms_version = self.terms_version(&terms_url);
        terms_url
            .query_pairs_mut()
            .append_pair("version", &terms_version);
        self.page(
            "Confirm sign-in",
            &format!(r#"<h1>Confirm sign-in</h1>
            <form method="post" action="/signin/confirm" data-action="confirm" hidden>
              <p>Read the <a href="{}" target="_blank" rel="noopener noreferrer">Terms of Service (opens in a new tab)</a>.</p>
              <div><input id="terms-version" type="checkbox" name="terms_version" value="{terms_version}" required>
              <label for="terms-version">I agree to the Terms of Service.</label></div>
              <button type="submit">Confirm sign-in</button>
            </form>
            <p role="status" id="status"></p>
            <noscript><p>Enable JavaScript to confirm your sign-in link.</p></noscript>
            <a href="/signin">Back to sign in</a>"#, escape(terms_url.as_str())),
        )
    }

    pub(super) async fn redeem_magic_link(&self, req: &mut Request) -> Result<Response> {
        let params = form(req).await?.unwrap_or_default();
        let flow = cookie_hash(req, FLOW_COOKIE)?;
        let Some(token) = params.get("token").filter(|value| token_shape(value)) else {
            return self.api_error("invalid_link", 400);
        };
        let terms_url = self.terms_url()?;
        let version = self.terms_version(&terms_url);
        if params.get("terms_version") != Some(&version) {
            return self.api_error("terms_acceptance_required", 400);
        }
        let sub = match &flow {
            Some(flow) => {
                // A revoked invitation must not redeem a link sent before the revocation.
                match self.db.magic_email(flow, token).await? {
                    Some(address) if !self.settings.invites.allows(&address) => {
                        return self.api_error("invalid_link", 400);
                    }
                    Some(address) => {
                        self.db
                            .redeem_magic(flow, token, &address, &version)
                            .await?
                    }
                    None => None,
                }
            }
            None => None,
        };
        let Some(sub) = sub else {
            let failure = self.db.link_failure(flow.as_deref(), token).await?;
            return self.api_error(failure.code(), 400);
        };
        self.signed_in(req, &sub, flow.as_deref().unwrap_or_default())
            .await
    }

    fn terms_url(&self) -> Result<Url> {
        let configured = self.env.var("AUTH_TERMS_URL")?.to_string();
        Url::parse(&configured)
            .ok()
            .filter(|url| {
                url.scheme() == "https"
                    && url.username().is_empty()
                    && url.password().is_none()
                    && url.path() == "/legal/terms"
                    && url.query().is_none()
                    && url.fragment().is_none()
            })
            .ok_or_else(super::config_error)
    }

    fn terms_version(&self, url: &Url) -> String {
        let config = match url.host_str() {
            Some("localhost" | "127.0.0.1" | "[::1]") => {
                include_str!("../../../../src/lib/server/legal/preview.json")
            }
            Some(host) if host.ends_with(".workers.dev") => {
                include_str!("../../../../src/lib/server/legal/preview.json")
            }
            _ => include_str!("../../../../src/lib/server/legal/config.json"),
        };
        let terms = include_str!("../../../../src/lib/server/legal/terms.md");
        let content = [terms, config, &self.settings.name].join("\0");
        format!("{:x}", Sha256::digest(content))
    }

    pub(super) async fn logout_page(&self, req: &Request) -> Result<Response> {
        let url = req.url()?;
        let Some(mut params) = parameters(url.query().unwrap_or_default()) else {
            return self.page_error("Invalid sign-out request.", 400);
        };
        if let Some(token) = params.remove("id_token_hint") {
            let Some(hint) = self.settings.signing.logout_hint(&token) else {
                return self.page_error("Invalid sign-out request.", 400);
            };
            if hint.iss != self.settings.issuer
                || params
                    .get("client_id")
                    .is_some_and(|client| client != &hint.aud)
            {
                return self.page_error("Invalid sign-out request.", 400);
            }
            if let Some(hash) = cookie_hash(req, SESSION_COOKIE)? {
                if let Some(session) = self.db.session(&hash).await? {
                    if hint.sub != session.sub {
                        return self
                            .page_error("This sign-out request belongs to another account.", 400);
                    }
                }
            }
            params.insert("client_id".into(), hint.aud);
        }
        if !self.valid_logout(&params) {
            return self.page_error("Invalid sign-out request.", 400);
        }
        let mut content = r#"<h1>Sign out</h1><form action="/logout" method="post">"#.to_string();
        for field in ["client_id", "post_logout_redirect_uri", "state"] {
            if let Some(value) = params.get(field) {
                content.push_str(&format!(
                    r#"<input type="hidden" name="{field}" value="{}">"#,
                    escape(value)
                ));
            }
        }
        content.push_str(
            r#"<button type="submit">Sign out</button></form><a href="/">Back to account</a>"#,
        );
        self.page("Sign out", &content)
    }

    pub(super) async fn logout(&self, req: &mut Request) -> Result<Response> {
        let Some(params) = form(req).await? else {
            return self.page_error("Invalid sign-out request.", 400);
        };
        if !self.valid_logout(&params) {
            return self.page_error("Invalid sign-out request.", 400);
        }
        self.db
            .logout(
                cookie_hash(req, SESSION_COOKIE)?.as_deref(),
                cookie_hash(req, FLOW_COOKIE)?.as_deref(),
            )
            .await?;
        self.schedule_mail_logout();
        let mut response = if let Some(redirect) = params.get("post_logout_redirect_uri") {
            let pairs = params.get("state").map(|state| [("state", state.as_str())]);
            redirect_to(callback(
                redirect,
                pairs.as_ref().map_or(&[], |pair| &pair[..]),
            ))?
        } else {
            self.page(
                "Signed out",
                r#"<h1>Signed out</h1><a href="/signin">Sign in</a>"#,
            )?
        };
        set_cookie(&mut response, SESSION_COOKIE, "", 0)?;
        set_cookie(&mut response, FLOW_COOKIE, "", 0)?;
        Ok(response)
    }

    fn valid_logout(&self, params: &Params) -> bool {
        if let Some(redirect) = params.get("post_logout_redirect_uri") {
            return params
                .get("client_id")
                .and_then(|id| self.settings.client(id))
                .is_some_and(|client| client.post_logout_redirect_uris.contains(redirect))
                && params.get("state").is_none_or(|state| bounded(state));
        }
        !params.contains_key("state")
    }

    pub(super) fn page_error(&self, message: &str, status: u16) -> Result<Response> {
        Ok(self
            .page(
                "Something went wrong",
                &failure_content(message, self.step, self.request_id),
            )?
            .with_status(status))
    }

    pub(super) fn page(&self, title: &str, content: &str) -> Result<Response> {
        // The form submission stays on the issuer. Chromium also applies form-action
        // to the subsequent redirect, so include the registered client origins.
        let callbacks = self
            .settings
            .clients
            .iter()
            .flat_map(|client| {
                client
                    .redirect_uris
                    .iter()
                    .chain(&client.post_logout_redirect_uris)
            })
            .filter_map(|uri| Url::parse(uri).ok())
            .map(|url| url.origin().ascii_serialization())
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect::<Vec<_>>()
            .join(" ");
        document(
            title,
            &self.settings.name,
            Some(&self.settings.rum),
            self.request_id,
            content,
            &callbacks,
        )
    }
}

/// The failure body every sign-in step shares: what failed, where, the request
/// ID to quote, and a way to start again.
fn failure_content(message: &str, step: &str, request_id: &str) -> String {
    format!(
        r#"<h1>{}</h1><p>Step: <strong data-failure-step>{}</strong></p><p>Request ID {request_id}</p><a href="/signin" data-retry>Start sign-in again</a>"#,
        escape(message),
        escape(step),
    )
}

/// A failure page for requests that could not load the account settings or the
/// database, so even those show their step, a retry and the request ID.
pub(super) fn unavailable_page(env: &Env, step: &str, request_id: &str) -> Result<Response> {
    let name = env
        .var("APP_NAME")
        .map(|value| value.to_string())
        .ok()
        .filter(|value| bounded(value))
        .unwrap_or_else(|| "Account".into());
    let rum = env
        .var("CF_RUM_TOKEN")
        .map(|value| value.to_string())
        .ok()
        .filter(|value| value.len() == 32 && value.bytes().all(|b| b.is_ascii_hexdigit()));
    let content = failure_content(
        "The account service is temporarily unavailable. Try again shortly.",
        step,
        request_id,
    );
    Ok(document(
        "Something went wrong",
        &name,
        rum.as_deref(),
        request_id,
        &content,
        "",
    )?
    .with_status(503))
}

fn document(
    title: &str,
    name: &str,
    rum: Option<&str>,
    request_id: &str,
    content: &str,
    form_action: &str,
) -> Result<Response> {
    let nonce = crate::request_id()?;
    let beacon = rum.map_or_else(String::new, |token| {
        format!(
            r#"
<script nonce="{nonce}" defer src="https://static.cloudflareinsights.com/beacon.min.js"
  data-cf-beacon='{{"token":"{token}","spa":false}}'></script>"#
        )
    });
    let response = Response::from_html(format!(
        r#"<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="request-id" content="{request_id}">
<meta name="robots" content="noindex, nofollow">
<title>{title} · {name}</title>
<link rel="stylesheet" href="/account.css">
<script nonce="{nonce}" defer src="/account.js"></script>{beacon}
</head><body><main>{content}</main></body></html>"#,
        title = escape(title),
        name = escape(name),
    ))?;
    response.headers().set("Content-Security-Policy", &format!(
        "default-src 'none'; style-src 'self'; script-src 'nonce-{nonce}' 'strict-dynamic' 'self' https://static.cloudflareinsights.com; connect-src 'self' https://cloudflareinsights.com; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self' {form_action}"))?;
    Ok(response)
}

pub(super) fn escape(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}
