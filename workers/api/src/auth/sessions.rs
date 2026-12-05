use p256::elliptic_curve::subtle::ConstantTimeEq;
use serde_json::json;
use worker::{wasm_bindgen::JsValue, Method, Request, RequestInit, Response, Result};

use super::{cookie_hash, digest, form, set_cookie, Auth, FLOW_COOKIE, SESSION_COOKIE};

const PAGE: &str = "/account/sessions";

impl Auth<'_> {
    pub(super) async fn sessions(&self, req: &Request, page: bool) -> Result<Response> {
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return self.session_required(page);
        };
        let sessions = self.db.active_sessions(&hash).await?;
        if sessions.is_empty() {
            return self.session_required(page);
        }
        let view = json!({ "sessions": sessions, "csrf_token": csrf_token(&hash) });
        if !page {
            return Response::from_json(&view);
        }
        self.render_account_page(
            PAGE,
            view,
            "The session page is temporarily unavailable.",
            "'self'",
        )
        .await
    }

    pub(super) async fn render_account_page(
        &self,
        path: &str,
        view: serde_json::Value,
        unavailable: &str,
        form_targets: &str,
    ) -> Result<Response> {
        let Ok(renderer) = self.env.service("ACCOUNT_SHELL") else {
            return self.page_error(unavailable, 503);
        };
        let headers = worker::Headers::new();
        headers.set("Content-Type", "application/json")?;
        let payload = json!({
            "view": view,
            "appName": self.settings.name,
            "rumToken": self.settings.rum,
            "requestId": self.request_id
        });
        let mut init = RequestInit::new();
        init.with_method(Method::Post)
            .with_headers(headers)
            .with_body(Some(JsValue::from_str(&payload.to_string())));
        let req = Request::new_with_init(self.settings.origin.join(path)?.as_str(), &init)?;
        let mut rendered = renderer.fetch_request(req).await?;
        if rendered.status_code() != 200 {
            return self.page_error(unavailable, 503);
        }
        let Some(policy) = rendered.headers().get("Content-Security-Policy")? else {
            return self.page_error(unavailable, 503);
        };
        let policy = policy
            .split(';')
            .map(str::trim)
            .filter(|directive| !directive.starts_with("form-action "))
            .collect::<Vec<_>>()
            .join("; ");
        let mut response = Response::from_html(rendered.text().await?)?;
        response.headers_mut().set(
            "Content-Security-Policy",
            &format!("{policy}; form-action {form_targets}"),
        )?;
        Ok(response)
    }

    pub(super) async fn revoke_sessions(
        &self,
        req: &mut Request,
        page: bool,
        all: bool,
    ) -> Result<Response> {
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return self.session_required(page);
        };
        if self.db.session(&hash).await?.is_none() {
            return self.session_required(page);
        }
        let params = form(req).await?.unwrap_or_default();
        if !params
            .get("csrf_token")
            .is_some_and(|token| bool::from(token.as_bytes().ct_eq(csrf_token(&hash).as_bytes())))
        {
            return self.session_error(
                "invalid_csrf",
                "Reload the session page and try again.",
                403,
                page,
            );
        }
        let signed_out = if all {
            if !self.db.revoke_all_sessions(&hash).await? {
                return self.session_required(page);
            }
            true
        } else {
            let Some(id) = params.get("session_id").filter(|id| valid_session_id(id)) else {
                return self.session_error(
                    "invalid_session_id",
                    "Choose a session to sign out.",
                    400,
                    page,
                );
            };
            let Some(revoked) = self.db.revoke_session(&hash, id).await? else {
                return self.session_error(
                    "session_not_found",
                    "That session is no longer active.",
                    404,
                    page,
                );
            };
            revoked == hash
        };
        self.schedule_mail_logout();
        let mut response = if page {
            self.redirect(if signed_out { "/signin" } else { PAGE })?
        } else {
            Response::empty()?.with_status(204)
        };
        if signed_out {
            set_cookie(&mut response, SESSION_COOKIE, "", 0)?;
            set_cookie(&mut response, FLOW_COOKIE, "", 0)?;
        }
        Ok(response)
    }

    fn session_required(&self, page: bool) -> Result<Response> {
        if page {
            self.redirect("/signin")
        } else {
            self.api_error("session_required", 401)
        }
    }

    fn session_error(
        &self,
        code: &str,
        message: &str,
        status: u16,
        page: bool,
    ) -> Result<Response> {
        if page {
            self.page_error(message, status)
        } else {
            self.api_error(code, status)
        }
    }
}

fn csrf_token(hash: &str) -> String {
    digest(&format!("session-management:{hash}"))
}

pub(super) fn valid_session_id(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|byte| byte.is_ascii_hexdigit())
}

pub(super) fn device_label(agent: &str) -> String {
    let browser = if ["Edg/", "EdgA/", "EdgiOS/"]
        .iter()
        .any(|tag| agent.contains(tag))
    {
        "Edge"
    } else if agent.contains("OPR/") || agent.contains("OPT/") {
        "Opera"
    } else if agent.contains("Firefox/") || agent.contains("FxiOS/") {
        "Firefox"
    } else if agent.contains("Chrome/") || agent.contains("CriOS/") {
        "Chrome"
    } else if agent.contains("Safari/") {
        "Safari"
    } else {
        "Unknown browser"
    };
    let device = if agent.contains("iPhone") {
        "iPhone"
    } else if agent.contains("iPad") {
        "iPad"
    } else if agent.contains("Android") {
        "Android"
    } else if agent.contains("Windows") {
        "Windows"
    } else if agent.contains("Macintosh") {
        "Mac"
    } else if agent.contains("CrOS") {
        "ChromeOS"
    } else if agent.contains("Linux") {
        "Linux"
    } else {
        return browser.into();
    };
    format!("{browser} on {device}")
}
