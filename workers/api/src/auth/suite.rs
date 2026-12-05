use p256::elliptic_curve::subtle::ConstantTimeEq;
use worker::{Method, Request, Response, Result};

use super::{cookie_hash, digest, form, redirect_to, Auth, SESSION_COOKIE};
use crate::billing::suite::{self, AccountPage, StorageChange, StorageRejection};

pub(super) const APPS: &str = "/account/apps";
pub(super) const PLAN: &str = "/account/plan";
pub(super) const MANAGE: &str = "/account/plan/manage";

impl Auth<'_> {
    pub(super) async fn suite_route(&self, req: &mut Request, path: &str) -> Result<Response> {
        self.suite_route_inner(req, path).await.or_else(|_| {
            self.page_error(
                "The suite is temporarily unavailable. Try again shortly.",
                503,
            )
        })
    }

    async fn suite_route_inner(&self, req: &mut Request, path: &str) -> Result<Response> {
        let Some(issuer) = suite::issuer(self.env)? else {
            return self.page_error("Page not found.", 404);
        };
        let post = req.method() == Method::Post;
        if post && req.headers().get("origin")?.as_deref() != Some(&self.settings.issuer) {
            return self.page_error("Reload Your plan and try again.", 403);
        }
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return self.redirect("/signin");
        };
        let Some(session) = self.db.session(&hash).await? else {
            return self.redirect("/signin");
        };
        let csrf_token = digest(&format!("suite-plan:{hash}"));
        let mut change = None;
        if post {
            let params = form(req).await?.unwrap_or_default();
            if !params
                .get("csrf_token")
                .is_some_and(|token| bool::from(token.as_bytes().ct_eq(csrf_token.as_bytes())))
            {
                return self.page_error("Reload Your plan and try again.", 403);
            }
            // Only a valid session and CSRF token can use the member's quota.
            if !self
                .env
                .rate_limiter("AUTH_RATE")?
                .limit(format!("suite-plan:{}", session.sub))
                .await?
                .success
            {
                return self.page_error("Too many requests. Try again shortly.", 429);
            }
            if path == MANAGE {
                let Some(checkout) = params.get("checkout") else {
                    return self.page_error("Choose a subscription to manage.", 400);
                };
                return match suite::manage_plan(
                    self.env,
                    &issuer,
                    self.request_id,
                    &session.sub,
                    checkout,
                )
                .await?
                {
                    Some(portal) => redirect_to(portal),
                    None => self.page_error("That subscription is unavailable.", 404),
                };
            }
            change = match params.get("action").map(String::as_str) {
                Some("quote") => match params
                    .get("extra_storage_gb")
                    .and_then(|value| value.parse().ok())
                {
                    Some(cap) => Some(StorageChange::Quote(cap)),
                    None => {
                        let (_, message, status) = StorageRejection::InvalidCap.details();
                        return self.page_error(message, status);
                    }
                },
                Some("activate") => params.get("quote_id").cloned().map(StorageChange::Activate),
                _ => None,
            };
            if change.is_none() {
                return self.page_error("Review a storage estimate before confirming.", 400);
            }
        }
        let view = match suite::account_page(
            self.env,
            &issuer,
            self.request_id,
            &session.sub,
            &csrf_token,
            self.closure_requests_enabled(),
            change,
        )
        .await?
        {
            AccountPage::Render(view) => view,
            AccountPage::Activated => return self.redirect(PLAN),
            AccountPage::Rejected(rejection) => {
                let (_, message, status) = rejection.details();
                return self.page_error(message, status);
            }
            AccountPage::NotFound => return self.page_error("Page not found.", 404),
        };
        self.render_account_page(
            path,
            view,
            "The suite page is temporarily unavailable.",
            "'self' https://billing.stripe.com",
        )
        .await
    }
}
