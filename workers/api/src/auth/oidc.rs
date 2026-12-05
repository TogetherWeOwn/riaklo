use serde_json::json;
use worker::{Request, Response, Result};

use super::mail;
use super::protocol::Params;
use super::protocol::{
    bounded, callback, digest, parameters, token_shape, verifier_shape, Authorization, TOKEN_TTL,
};
use super::store::{Tokens, FLOW_TTL};
use super::{cookie_hash, form, now, redirect_to, set_cookie, Auth, FLOW_COOKIE, SESSION_COOKIE};

impl Auth<'_> {
    pub(super) async fn authorize(&self, req: &Request) -> Result<Response> {
        let session = cookie_hash(req, SESSION_COOKIE)?;
        self.authorize_for_session(req, session.as_deref()).await
    }

    pub(super) async fn authorize_for_session(
        &self,
        req: &Request,
        session_hash: Option<&str>,
    ) -> Result<Response> {
        let url = req.url()?;
        let Some(params) = parameters(url.query().unwrap_or_default()) else {
            return self.page_error("Invalid sign-in request.", 400);
        };
        let (Some(client_id), Some(redirect)) =
            (params.get("client_id"), params.get("redirect_uri"))
        else {
            return self.page_error("Invalid sign-in request.", 400);
        };
        if !self.valid_redirect(client_id, redirect) {
            return self.page_error("This app cannot use that sign-in address.", 400);
        }
        let state = params.get("state").filter(|value| bounded(value));
        let fail = |error| {
            self.authorization_callback(redirect, ("error", error), state.map(String::as_str))
        };
        if params.contains_key("state") && state.is_none() {
            return fail("invalid_request");
        }
        if params.get("response_type").map(String::as_str) != Some("code") {
            return fail("unsupported_response_type");
        }
        let scope = params.get("scope").map(String::as_str);
        let allowed_scope = if client_id == mail::CLIENT_ID {
            matches!(scope, Some(mail::SCOPE | "email openid"))
        } else {
            scope == Some("openid")
        };
        if !allowed_scope {
            return fail("invalid_scope");
        }
        if params.contains_key("request") || params.contains_key("request_uri") {
            return fail("request_not_supported");
        }
        if params
            .get("response_mode")
            .is_some_and(|mode| mode != "query")
        {
            return fail("invalid_request");
        }
        let nonce = params.get("nonce");
        if nonce.is_some_and(|value| !bounded(value)) {
            return fail("invalid_request");
        }
        let Some(challenge) = params
            .get("code_challenge")
            .filter(|value| token_shape(value))
        else {
            return fail("invalid_request");
        };
        if params.get("code_challenge_method").map(String::as_str) != Some("S256") {
            return fail("invalid_request");
        }
        let max_age = match params
            .get("max_age")
            .map(|value| value.parse::<u64>())
            .transpose()
        {
            Ok(age) => age,
            Err(_) => return fail("invalid_request"),
        };
        let prompt = params.get("prompt").map(String::as_str);
        if !matches!(prompt, None | Some("none" | "login")) {
            return fail("invalid_request");
        }
        let authorization = Authorization {
            client_id: client_id.clone(),
            redirect_uri: redirect.clone(),
            state: state.cloned(),
            nonce: nonce.cloned(),
            challenge: challenge.clone(),
        };
        if prompt != Some("login") && max_age != Some(0) {
            if let Some(session_hash) = session_hash {
                if let Some(session) = self.db.session(session_hash).await? {
                    if max_age.is_none_or(|age| now().saturating_sub(session.auth_time) <= age) {
                        return self.issue_authorization(session_hash, &authorization).await;
                    }
                }
            }
        }
        if prompt == Some("none") {
            return fail("login_required");
        }
        let flow = self.db.start_flow(Some(&authorization)).await?;
        let mut response = self.redirect("/signin")?;
        set_cookie(&mut response, FLOW_COOKIE, &flow, FLOW_TTL)?;
        Ok(response)
    }

    pub(super) async fn continue_signin(&self, req: &Request) -> Result<Response> {
        let (Some(flow), Some(session)) = (
            cookie_hash(req, FLOW_COOKIE)?,
            cookie_hash(req, SESSION_COOKIE)?,
        ) else {
            return self.page_error(
                "This sign-in has expired. Return to the app and try again.",
                400,
            );
        };
        let Some(authorization) = self.db.finish_flow(&flow, &session).await? else {
            return self.page_error(
                "This sign-in has expired. Return to the app and try again.",
                400,
            );
        };
        let authorization = serde_json::from_str(&authorization)?;
        let mut response = self.issue_authorization(&session, &authorization).await?;
        set_cookie(&mut response, FLOW_COOKIE, "", 0)?;
        Ok(response)
    }

    async fn issue_authorization(
        &self,
        session: &str,
        authorization: &Authorization,
    ) -> Result<Response> {
        if !self.valid_redirect(&authorization.client_id, &authorization.redirect_uri) {
            return self.page_error("This app cannot use that sign-in address.", 400);
        }
        let code = self.db.issue_code(session, authorization).await?;
        let result = match code.as_deref() {
            Some(code) => ("code", code),
            None => ("error", "login_required"),
        };
        self.authorization_callback(
            &authorization.redirect_uri,
            result,
            authorization.state.as_deref(),
        )
    }

    fn authorization_callback(
        &self,
        redirect: &str,
        result: (&str, &str),
        state: Option<&str>,
    ) -> Result<Response> {
        let mut params = vec![result, ("iss", &self.settings.issuer)];
        if let Some(state) = state {
            params.push(("state", state));
        }
        if result.0 == "error" {
            params.push(("error_description", self.request_id));
        }
        redirect_to(callback(redirect, &params))
    }

    fn valid_redirect(&self, client_id: &str, redirect: &str) -> bool {
        self.settings.client(client_id).is_some_and(|client| {
            client
                .redirect_uris
                .iter()
                .any(|allowed| allowed == redirect)
        })
    }

    pub(super) async fn token(&self, req: &mut Request) -> Result<Response> {
        if req.url()?.query().is_some() || req.headers().has("authorization")? {
            return self.api_error("invalid_request", 400);
        }
        let Some(params) = form(req).await? else {
            return self.api_error("invalid_request", 400);
        };
        match params.get("grant_type").map(String::as_str) {
            Some("authorization_code") => self.exchange_code(&params).await,
            Some("refresh_token") => self.exchange_refresh(&params).await,
            _ => self.api_error("unsupported_grant_type", 400),
        }
    }

    async fn exchange_code(&self, params: &Params) -> Result<Response> {
        let (Some(client), Some(redirect), Some(code), Some(verifier)) = (
            params.get("client_id"),
            params.get("redirect_uri"),
            params.get("code"),
            params.get("code_verifier"),
        ) else {
            return self.api_error("invalid_request", 400);
        };
        if params.contains_key("client_secret") || !self.valid_redirect(client, redirect) {
            return self.api_error("invalid_client", 400);
        }
        if !token_shape(code) || !verifier_shape(verifier) {
            return self.api_error("invalid_grant", 400);
        }
        let Some(grant) = self
            .db
            .redeem_code(code, client, redirect, &digest(verifier))
            .await?
        else {
            return self.api_error("invalid_grant", 400);
        };
        let auth: Authorization = serde_json::from_str(&grant.authorization)?;
        let allow_refresh = self
            .settings
            .client(client)
            .is_some_and(|client| client.allow_refresh);
        let mail = client == mail::CLIENT_ID;
        let Some((tokens, profile)) = self
            .db
            .issue_tokens(&grant, client, allow_refresh, mail)
            .await?
        else {
            return self.api_error("invalid_grant", 400);
        };
        let time = now();
        let mut claims = json!({
            "iss": self.settings.issuer, "sub": grant.sub, "aud": auth.client_id,
            "auth_time": grant.auth_time, "iat": time, "exp": time + TOKEN_TTL,
        });
        if let Some(nonce) = auth.nonce {
            claims["nonce"] = json!(nonce);
        }
        if let Some(profile) = profile {
            claims["sid"] = json!(profile.sid);
            claims["credential_epoch"] = json!(profile.credential_epoch);
            claims["email"] = json!(profile.email);
            claims["email_verified"] = json!(true);
            claims["email_version"] = json!(profile.email_version);
        }
        let id_token = self.settings.signing.jwt("JWT", &claims);
        self.token_response(
            &tokens,
            Some(id_token),
            if mail { mail::SCOPE } else { "openid" },
        )
    }

    async fn exchange_refresh(&self, params: &Params) -> Result<Response> {
        let (Some(client), Some(token)) = (params.get("client_id"), params.get("refresh_token"))
        else {
            return self.api_error("invalid_request", 400);
        };
        if params.contains_key("client_secret") || self.settings.client(client).is_none() {
            return self.api_error("invalid_client", 400);
        }
        if !self
            .settings
            .client(client)
            .is_some_and(|client| client.allow_refresh)
        {
            return self.api_error("unauthorized_client", 400);
        }
        if params.get("scope").is_some_and(|scope| scope != "openid") {
            return self.api_error("invalid_scope", 400);
        }
        if !token_shape(token) {
            return self.api_error("invalid_grant", 400);
        }
        let Some(tokens) = self.db.rotate_refresh(token, client).await? else {
            return self.api_error("invalid_grant", 400);
        };
        self.token_response(&tokens, None, "openid")
    }

    fn token_response(
        &self,
        tokens: &Tokens,
        id_token: Option<String>,
        scope: &str,
    ) -> Result<Response> {
        let mut body = serde_json::to_value(tokens)?;
        body["token_type"] = json!("Bearer");
        body["scope"] = json!(scope);
        if let Some(id_token) = id_token {
            body["id_token"] = json!(id_token);
        }
        Response::from_json(&body)
    }

    pub(super) async fn userinfo(&self, req: &Request) -> Result<Response> {
        if let Some(token) = super::bearer_token(req)? {
            if self.settings.client(mail::CLIENT_ID).is_some() {
                if let Some(profile) = self.mail_userinfo(&token).await? {
                    return Response::from_json(&profile.email_claims());
                }
            }
            if let Some(sub) = self.db.userinfo(&token).await? {
                return Response::from_json(&json!({ "sub": sub }));
            }
        }
        let mut response = self.api_error("invalid_token", 401)?;
        response
            .headers_mut()
            .set("WWW-Authenticate", r#"Bearer error="invalid_token""#)?;
        Ok(response)
    }
}
