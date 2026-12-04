use std::collections::{BTreeMap, HashSet};

use p256::elliptic_curve::subtle::ConstantTimeEq;
use serde::{Deserialize, Serialize};
use serde_json::json;
use worker::{Request, Response, Result};

use super::store::epoch;
use super::{config_error, form, now, random_token, token_shape, Auth};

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
}

impl Auth<'_> {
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
        let mut statements = vec![
            self.db.statement(
                "INSERT INTO account_closures (id, sub, closed_at)
                 SELECT ?, sub, ? FROM accounts WHERE sub = ? ON CONFLICT(sub) DO NOTHING",
                &[id.as_str().into(), epoch(now()), sub.as_str().into()],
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
            "SELECT id, sub, closed_at FROM account_closures WHERE sub = ?",
            &[sub.as_str().into()],
        )?);
        let results = self.db.0.batch(statements).await?;
        let Some(closure) = results
            .last()
            .expect("closure lookup")
            .results::<Closure>()?
            .into_iter()
            .next()
        else {
            return self.api_error("account_not_found", 404);
        };
        self.deliver_mail_logout().await;
        Ok(Response::from_json(&closure)?.with_status(202))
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
                "SELECT c.id, c.sub, c.closed_at FROM account_closure_deliveries d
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
