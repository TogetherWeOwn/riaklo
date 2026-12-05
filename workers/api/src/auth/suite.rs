use p256::elliptic_curve::subtle::ConstantTimeEq;
use serde_json::json;
use worker::{Request, Response, Result};

use super::{cookie_hash, digest, form, redirect_to, Auth, SESSION_COOKIE};
use crate::billing::suite;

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
        if path == MANAGE && req.headers().get("origin")?.as_deref() != Some(&self.settings.issuer)
        {
            return self.page_error("Reload Your plan and try again.", 403);
        }
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return self.redirect("/signin");
        };
        let Some(session) = self.db.session(&hash).await? else {
            return self.redirect("/signin");
        };
        let csrf_token = digest(&format!("suite-plan:{hash}"));
        if path == MANAGE {
            let params = form(req).await?.unwrap_or_default();
            if !params
                .get("csrf_token")
                .is_some_and(|token| bool::from(token.as_bytes().ct_eq(csrf_token.as_bytes())))
            {
                return self.page_error("Reload Your plan and try again.", 403);
            }
            let Some(checkout) = params.get("checkout") else {
                return self.page_error("Choose a subscription to manage.", 400);
            };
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
        let (suite, plans) =
            suite::account_page(self.env, &issuer, self.request_id, &session.sub).await?;
        self.render_account_page(
            path,
            json!({
                "suite": suite,
                "plans": plans,
                "csrf_token": csrf_token
            }),
            "The suite page is temporarily unavailable.",
            "'self' https://billing.stripe.com",
        )
        .await
    }
}
