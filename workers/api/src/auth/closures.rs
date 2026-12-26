use std::collections::{BTreeMap, HashSet};

use p256::elliptic_curve::subtle::ConstantTimeEq;
use serde::{Deserialize, Serialize};
use serde_json::json;
use suite_core::billing::AccountId;
use worker::{Request, Response, Result};

use super::store::epoch;
use super::{
    bearer_token, config_error, cookie_hash, digest, form, now, random_token, token_shape, Auth,
    SESSION_COOKIE,
};

const RECENT_SIGNIN: u64 = 10 * 60;
const DOWNLOAD_WINDOW: u64 = 30 * 24 * 60 * 60;
const PAGE: usize = 100;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ClosureKeys {
    publisher: String,
    consumers: BTreeMap<String, String>,
}

#[derive(Deserialize, Serialize)]
struct Closure {
    id: String,
    sub: String,
    closed_at: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    account_closed_at: Option<u64>,
}

#[derive(Deserialize)]
struct Delivery {
    id: String,
    sub: String,
    delete_after: u64,
    account_closed_at: Option<u64>,
    phase: String,
}

impl Auth<'_> {
    pub(super) fn closure_requests_enabled(&self) -> bool {
        self.env
            .var("ACCOUNT_CLOSURE_REQUESTS_ENABLED")
            .is_ok_and(|value| value.to_string() == "true")
    }

    fn closure_keys(&self) -> Result<Option<ClosureKeys>> {
        let Ok(secret) = self.env.secret("ACCOUNT_CLOSURE_KEYS") else {
            return Ok(None);
        };
        let keys: ClosureKeys = serde_json::from_str(&secret.to_string())?;
        let mut seen = HashSet::from([keys.publisher.as_str()]);
        if !token_shape(&keys.publisher)
            || !(1..=32).contains(&keys.consumers.len())
            || !keys.consumers.iter().all(|(client, key)| {
                self.settings.client(client).is_some() && token_shape(key) && seen.insert(key)
            })
        {
            return Err(config_error());
        }
        Ok(Some(keys))
    }

    pub(super) async fn publish_closure(&self, req: &mut Request) -> Result<Response> {
        let Some(keys) = self.closure_keys()? else {
            return self.api_error("not_found", 404);
        };
        if !bearer(req)?.is_some_and(|token| matches_key(&token, &keys.publisher)) {
            return self.api_error("invalid_token", 401);
        }
        let params = form(req).await?.unwrap_or_default();
        let Some(sub) = params.get("sub").filter(|sub| token_shape(sub)) else {
            return self.api_error("invalid_subject", 400);
        };

        let id = random_token()?;
        let time = now();
        let account_closed_at = match params.get("account_closed_at").map(|date| date.parse()) {
            None => time,
            Some(Ok(date)) if (1..=time).contains(&date) => date,
            Some(_) => return self.api_error("invalid_account_closed_at", 400),
        };
        if params.contains_key("account_closed_at")
            && self
                .db
                .scalar::<u64>(
                    "SELECT created_at FROM accounts WHERE sub = ? AND created_at > ?",
                    &[sub.as_str().into(), epoch(account_closed_at)],
                    "created_at",
                )
                .await?
                .is_some()
        {
            return self.api_error("invalid_account_closed_at", 400);
        }
        let mut statements = vec![
            self.db.statement(
                "INSERT INTO account_closures (id, sub, closed_at, account_closed_at)
                 SELECT ?1, sub, ?2, ?4 FROM accounts WHERE sub = ?3
                 AND NOT EXISTS (SELECT 1 FROM account_closure_windows w WHERE w.sub = ?3)
                 ON CONFLICT(sub) DO NOTHING",
                &[
                    id.as_str().into(),
                    epoch(time),
                    sub.as_str().into(),
                    epoch(account_closed_at),
                ],
            )?,
            self.db.statement(
                "DELETE FROM auth_sessions WHERE sub = ?
                 AND EXISTS (SELECT 1 FROM account_closures WHERE id = ?)",
                &[sub.as_str().into(), id.as_str().into()],
            )?,
        ];
        for client in keys.consumers.keys() {
            statements.push(self.db.statement(
                "INSERT INTO account_closure_deliveries (closure_id, client_id)
                 SELECT id, ? FROM account_closures WHERE id = ?",
                &[client.as_str().into(), id.as_str().into()],
            )?);
        }
        statements.push(self.db.statement(
            "SELECT id, sub, closed_at, account_closed_at FROM account_closures WHERE sub = ?",
            &[sub.as_str().into()],
        )?);
        statements.push(self.db.statement(
            "SELECT id FROM account_closure_windows WHERE sub = ?",
            &[sub.as_str().into()],
        )?);
        statements.push(self.db.statement(
            "SELECT sub FROM account_tombstones WHERE sub = ?",
            &[sub.as_str().into()],
        )?);
        let results = self.db.0.batch(statements).await?;
        if let Some(closure) = results[results.len() - 3]
            .results::<Closure>()?
            .into_iter()
            .next()
        {
            self.schedule_mail_logout();
            return Ok(Response::from_json(&closure)?.with_status(202));
        }
        if !results[results.len() - 2]
            .results::<serde_json::Value>()?
            .is_empty()
        {
            return self.api_error("download_window_active", 409);
        }
        if !results[results.len() - 1]
            .results::<serde_json::Value>()?
            .is_empty()
        {
            return Ok(Response::empty()?.with_status(204));
        }
        self.api_error("account_not_found", 404)
    }

    async fn request_closure(
        &self,
        keys: &ClosureKeys,
        sub: &str,
        session_hash: &str,
    ) -> Result<()> {
        let id = random_token()?;
        let time = now();
        let mut statements = vec![self.db.statement(
            "INSERT INTO account_closure_windows (id, sub, delete_after, account_closed_at)
             SELECT ?1, s.sub, ?2, ?5 FROM auth_sessions s WHERE s.token_hash = ?3
                AND s.sub = ?4 AND s.expires_at > ?5
                AND NOT EXISTS (SELECT 1 FROM account_closures c WHERE c.sub = ?4)
             ON CONFLICT(sub) DO NOTHING",
            &[
                id.as_str().into(),
                epoch(time + DOWNLOAD_WINDOW),
                session_hash.into(),
                sub.into(),
                epoch(time),
            ],
        )?];
        for client in keys.consumers.keys() {
            statements.push(self.db.statement(
                "INSERT INTO account_closure_window_deliveries (closure_id, client_id)
                 SELECT id, ? FROM account_closure_windows WHERE id = ?",
                &[client.as_str().into(), id.as_str().into()],
            )?);
        }
        self.db.0.batch(statements).await?;
        Ok(())
    }

    pub(super) async fn close_account(&self, req: &mut Request, submit: bool) -> Result<Response> {
        if !self.closure_requests_enabled() {
            return self.page_error("Page not found.", 404);
        }
        let Some(keys) = self.closure_keys()? else {
            return self.page_error("Account closure is temporarily unavailable.", 503);
        };
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return self.redirect("/signin");
        };
        let Some(session) = self.db.session(&hash).await? else {
            return self.redirect("/signin");
        };
        let csrf = digest(&format!("account-closure:{hash}"));
        let deadline = self.closure_deadline(&session.sub).await?;
        let closing = deadline.is_some();
        if !closing && now().saturating_sub(session.auth_time) >= RECENT_SIGNIN {
            if submit {
                return self.page_error("Sign in again before closing your account.", 403);
            }
            return self.page(
                "Sign in again",
                r#"<h1>Sign in again</h1>
                <p>To protect your account, sign in again before closing it.</p>
                <p><a href="/signin">Sign in</a></p>"#,
            );
        }
        if submit {
            let params = form(req).await?.unwrap_or_default();
            if params.get("confirm").map(String::as_str) != Some("close")
                || !params
                    .get("csrf_token")
                    .is_some_and(|token| matches_key(token, &csrf))
            {
                return self.page_error("Reload the account closure page and confirm again.", 403);
            }
            if !closing
                && crate::billing::suite::end_renewals(self.env, self.request_id, &session.sub)
                    .await
                    .is_err()
            {
                return self.page_error(
                    "We couldn't stop your plan from renewing, so your account is still open. Try again shortly.",
                    503,
                );
            }
            self.request_closure(&keys, &session.sub, &hash).await?;
            return self.redirect("/account/close");
        }
        if let Some(deadline) = deadline {
            let plan_link = if crate::billing::suite::issuer(self.env)?.is_some() {
                r#"<p><a href="/account/plan">Your plan and exports</a></p>"#
            } else {
                ""
            };
            return self.page(
                "Account closing",
                &format!(r#"<h1>Account closing</h1>
                <p>Your account is closed to new work. You can still sign in to open, download and export your files until <time datetime="{iso}">{date} UTC</time>. After that your files are deleted.</p>
                <p>Open the app where your files are stored to export them.</p>
                {plan_link}<a href="/">Back to account</a>"#,
                    iso = utc_date_iso(deadline),
                    date = utc_date_long(deadline),
                ),
            );
        }
        let renewal = if crate::billing::suite::renewals_apply(self.env) {
            "<li>Any paid plan stops renewing at the end of its current billing period, so you are not charged again.</li>"
        } else {
            ""
        };
        self.page("Close your account", &format!(r#"<h1>Close your account</h1>
            <p>Closing is permanent. This is what happens:</p>
            <ul>
              <li>For 30 days you can still sign in to open, download and export your files. Editing and uploads stop.</li>
              <li>After 30 days sign-in stops and your files are deleted.</li>
              {renewal}
            </ul>
            <form method="post" action="/account/close">
              <input type="hidden" name="csrf_token" value="{csrf}">
              <label><input type="checkbox" name="confirm" value="close" required> I want to close my account.</label>
              <button type="submit">Close my account</button>
            </form><a href="/">Back to account</a>"#))
    }

    async fn closure_deadline(&self, sub: &str) -> Result<Option<u64>> {
        self.db
            .scalar(
                "SELECT delete_after FROM account_closure_windows WHERE sub = ?1
                 UNION ALL SELECT closed_at FROM account_closures WHERE sub = ?1",
                &[sub.into()],
                "delete_after",
            )
            .await
    }

    pub(super) async fn app_session(&self, req: &Request) -> Result<Response> {
        if let Some(token) = bearer_token(req)? {
            if let Some((sub, delete_after)) = self.db.account_session(&token).await? {
                if delete_after.is_none_or(|deadline| deadline > now()) {
                    return Response::from_json(&json!({
                        "sub": sub,
                        "account_id": AccountId::from_oidc(&self.settings.issuer, &sub).as_str(),
                        "delete_after": delete_after,
                    }));
                }
            }
        }
        self.api_error("invalid_token", 401)
    }

    pub(super) async fn pending_closures(&self, req: &Request) -> Result<Response> {
        let Some(keys) = self.closure_keys()? else {
            return self.api_error("not_found", 404);
        };
        let Some(client) = consumer(req, &keys)? else {
            return self.api_error("invalid_token", 401);
        };
        let closures = self
            .db
            .statement(
                "SELECT c.id, c.sub, c.closed_at, c.account_closed_at FROM account_closure_deliveries d
             JOIN account_closures c ON c.id = d.closure_id
             WHERE d.client_id = ? ORDER BY c.closed_at, c.id LIMIT 100",
                &[client.into()],
            )?
            .all()
            .await?
            .results::<Closure>()?;
        Response::from_json(&json!({ "closures": closures }))
    }

    pub(super) async fn ack_closure(&self, req: &mut Request) -> Result<Response> {
        let Some(keys) = self.closure_keys()? else {
            return self.api_error("not_found", 404);
        };
        let Some(client) = consumer(req, &keys)? else {
            return self.api_error("invalid_token", 401);
        };
        let params = form(req).await?.unwrap_or_default();
        let Some(id) = params.get("id").filter(|id| token_shape(id)) else {
            return self.api_error("invalid_closure_id", 400);
        };
        self.db
            .statement(
                "DELETE FROM account_closure_deliveries WHERE client_id = ? AND closure_id = ?",
                &[client.into(), id.as_str().into()],
            )?
            .run()
            .await?;
        Ok(Response::empty()?.with_status(204))
    }

    pub(super) async fn app_closures(&self, req: &Request) -> Result<Response> {
        let Some(keys) = self.closure_keys()? else {
            return self.api_error("not_found", 404);
        };
        let Some(client) = consumer(req, &keys)? else {
            return self.api_error("invalid_token", 401);
        };
        let time = now();
        let deliveries = self
            .db
            .statement(
                "SELECT w.id, w.sub, w.delete_after, w.account_closed_at, 'window' AS phase, 0 AS last_sent_at
             FROM account_closure_window_deliveries d JOIN account_closure_windows w ON w.id = d.closure_id
             WHERE d.client_id = ?1 AND d.announced = 0 AND w.delete_after > ?2
             UNION ALL
             SELECT c.id, c.sub, c.closed_at AS delete_after, c.account_closed_at, 'purge' AS phase, d.last_sent_at
             FROM account_closure_deliveries d JOIN account_closures c ON c.id = d.closure_id
             WHERE d.client_id = ?1
             ORDER BY phase DESC, last_sent_at, delete_after, id LIMIT ?3",
                &[client.into(), epoch(time), epoch(PAGE as u64)],
            )?
            .all()
            .await?
            .results::<Delivery>()?;
        if deliveries.len() == PAGE {
            let sent: Vec<_> = deliveries.iter().map(|event| &event.id).collect();
            self.db
                .statement(
                    "UPDATE account_closure_deliveries SET last_sent_at = ?1
                     WHERE client_id = ?2 AND closure_id IN (SELECT value FROM json_each(?3))",
                    &[
                        epoch(time),
                        client.into(),
                        serde_json::to_string(&sent)?.into(),
                    ],
                )?
                .run()
                .await?;
        }
        let closures: Vec<_> = deliveries
            .into_iter()
            .map(|event| {
                let mut delivery = json!({
                    "id": event.id,
                    "account_id": AccountId::from_oidc(&self.settings.issuer, &event.sub).as_str(),
                    "delete_after": event.delete_after,
                    "phase": event.phase,
                });
                if let Some(date) = event.account_closed_at {
                    delivery["account_closed_at"] = date.into();
                }
                delivery
            })
            .collect();
        Response::from_json(&json!({ "closures": closures }))
    }

    pub(super) async fn ack_app_closure(&self, req: &mut Request) -> Result<Response> {
        let Some(keys) = self.closure_keys()? else {
            return self.api_error("not_found", 404);
        };
        let Some(client) = consumer(req, &keys)? else {
            return self.api_error("invalid_token", 401);
        };
        let params = form(req).await?.unwrap_or_default();
        let Some(id) = params.get("id").filter(|id| token_shape(id)) else {
            return self.api_error("invalid_closure_id", 400);
        };
        let sql = match params.get("phase").map(String::as_str) {
            Some("window") => {
                "UPDATE account_closure_window_deliveries SET announced = 1
                               WHERE client_id = ?1 AND closure_id = ?2"
            }
            Some("purge") => {
                "DELETE FROM account_closure_deliveries
                              WHERE client_id = ?1 AND closure_id = ?2"
            }
            _ => return self.api_error("invalid_phase", 400),
        };
        self.db
            .statement(sql, &[client.into(), id.as_str().into()])?
            .run()
            .await?;
        Ok(Response::empty()?.with_status(204))
    }
}

fn bearer(req: &Request) -> Result<Option<String>> {
    Ok(req.headers().get("authorization")?.and_then(|header| {
        let (scheme, token) = header.split_once(' ')?;
        (scheme.eq_ignore_ascii_case("Bearer") && token_shape(token)).then(|| token.to_owned())
    }))
}

fn matches_key(token: &str, key: &str) -> bool {
    bool::from(token.as_bytes().ct_eq(key.as_bytes()))
}

fn consumer<'a>(req: &Request, keys: &'a ClosureKeys) -> Result<Option<&'a str>> {
    let Some(token) = bearer(req)? else {
        return Ok(None);
    };
    let mut matched = None;
    for (client, key) in &keys.consumers {
        if matches_key(&token, key) {
            matched = Some(client.as_str());
        }
    }
    Ok(matched)
}

fn civil_date(epoch: u64) -> (u64, u64, u64) {
    let z = epoch / 86_400 + 719_468;
    let era = z / 146_097;
    let day_of_era = z - era * 146_097;
    let year_of_era =
        (day_of_era - day_of_era / 1_460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let shifted_month = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * shifted_month + 2) / 5 + 1;
    let month = if shifted_month < 10 {
        shifted_month + 3
    } else {
        shifted_month - 9
    };
    let year = year_of_era + era * 400 + u64::from(month <= 2);
    (year, month, day)
}

fn utc_date_iso(epoch: u64) -> String {
    let (year, month, day) = civil_date(epoch);
    format!("{year:04}-{month:02}-{day:02}")
}

fn utc_date_long(epoch: u64) -> String {
    const MONTHS: [&str; 12] = [
        "January",
        "February",
        "March",
        "April",
        "May",
        "June",
        "July",
        "August",
        "September",
        "October",
        "November",
        "December",
    ];
    let (year, month, day) = civil_date(epoch);
    format!("{} {day}, {year}", MONTHS[month as usize - 1])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn deadline_dates_are_utc_calendar_dates() {
        assert_eq!(utc_date_iso(0), "1970-01-01");
        assert_eq!(utc_date_iso(951_782_399), "2000-02-28");
        assert_eq!(utc_date_iso(951_782_400), "2000-02-29");
        assert_eq!(utc_date_iso(1_798_761_599), "2026-12-31");
        assert_eq!(utc_date_long(1_798_761_600), "January 1, 2027");
        assert_eq!(utc_date_long(1_803_000_000), "February 19, 2027");
    }
}
