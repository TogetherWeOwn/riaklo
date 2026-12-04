use serde::Deserialize;
use worker::{wasm_bindgen::JsValue, D1Database, D1PreparedStatement, Result};

use super::protocol::{digest, Authorization, CODE_TTL, TOKEN_TTL};
use super::{now, random_token};

pub(super) const FLOW_TTL: u64 = 20 * 60;
pub(super) const SESSION_TTL: u64 = 7 * 24 * 60 * 60;
const MAGIC_TTL: u64 = 10 * 60;
const CHALLENGE_TTL: u64 = 5 * 60;
const EMAIL_WINDOW: u64 = 10 * 60;

#[derive(Deserialize)]
pub(super) struct Session {
    pub sub: String,
    pub email: String,
    pub auth_time: u64,
}

#[derive(Deserialize)]
pub(super) struct Flow {
    pub authorization: Option<String>,
    pub ready_session_hash: Option<String>,
}

#[derive(Deserialize)]
pub(super) struct Credential {
    pub id: String,
    pub public_key: String,
    pub counter: u32,
}

#[derive(Deserialize)]
pub(super) struct Grant {
    pub session_hash: String,
    pub sub: String,
    pub auth_time: u64,
    pub expires_at: u64,
    pub authorization: String,
}

pub(super) struct Store(pub D1Database);

impl Store {
    fn statement(&self, sql: &str, values: &[JsValue]) -> Result<D1PreparedStatement> {
        self.0.prepare(sql).bind(values)
    }

    async fn row<T: for<'a> Deserialize<'a>>(
        &self,
        sql: &str,
        values: &[JsValue],
    ) -> Result<Option<T>> {
        self.statement(sql, values)?.first(None).await
    }

    async fn scalar<T: for<'a> Deserialize<'a>>(
        &self,
        sql: &str,
        values: &[JsValue],
        column: &str,
    ) -> Result<Option<T>> {
        self.statement(sql, values)?.first(Some(column)).await
    }

    pub async fn session(&self, hash: &str) -> Result<Option<Session>> {
        self.row(
            "SELECT s.sub, a.email, s.auth_time FROM auth_sessions s JOIN accounts a USING (sub)
             WHERE s.token_hash = ? AND s.expires_at > ?",
            &[hash.into(), epoch(now())],
        )
        .await
    }

    pub async fn start_session(
        &self,
        sub: &str,
        previous: Option<&str>,
        flow: &str,
    ) -> Result<Option<String>> {
        let session = random_token()?;
        let hash = digest(&session);
        let auth_time = now();
        // Repoint the pending authorization before deleting the old session, which can
        // cascade to other flows, challenges and bearer tokens held by that session.
        let results = self.0.batch(vec![
            self.statement(
                "INSERT INTO auth_sessions
                 SELECT ?, ?, ?, ? FROM signin_flows
                 WHERE token_hash = ? AND expires_at > ? AND ready_session_hash IS NULL",
                &[hash.as_str().into(), sub.into(), epoch(auth_time), epoch(auth_time + SESSION_TTL),
                  flow.into(), epoch(auth_time)],
            )?,
            self.statement(
                "UPDATE signin_flows SET ready_session_hash = ? WHERE token_hash = ?
                 AND ready_session_hash IS NULL AND EXISTS (SELECT 1 FROM auth_sessions WHERE token_hash = ?)",
                &[hash.as_str().into(), flow.into(), hash.as_str().into()],
            )?,
            self.statement(
                "DELETE FROM auth_sessions WHERE token_hash = ?
                 AND EXISTS (SELECT 1 FROM auth_sessions WHERE token_hash = ?)",
                &[nullable(previous), hash.into()],
            )?,
        ]).await?;
        Ok(results[0]
            .meta()?
            .and_then(|meta| meta.changes)
            .filter(|changes| *changes == 1)
            .map(|_| session))
    }

    pub async fn logout(&self, session: Option<&str>, flow: Option<&str>) -> Result<()> {
        self.0
            .batch(vec![
                self.statement(
                    "DELETE FROM auth_sessions WHERE token_hash = ?",
                    &[nullable(session)],
                )?,
                self.statement(
                    "DELETE FROM signin_flows WHERE token_hash = ?",
                    &[nullable(flow)],
                )?,
            ])
            .await?;
        Ok(())
    }

    pub async fn start_flow(&self, auth: Option<&Authorization>) -> Result<String> {
        let flow = random_token()?;
        let hash = digest(&flow);
        let authorization = auth.map(serde_json::to_string).transpose()?;
        self.statement(
            "INSERT INTO signin_flows (token_hash, authorization, expires_at) VALUES (?, ?, ?)",
            &[
                hash.into(),
                nullable(authorization.as_deref()),
                epoch(now() + FLOW_TTL),
            ],
        )?
        .run()
        .await?;
        Ok(flow)
    }

    pub async fn flow(&self, hash: &str) -> Result<Option<Flow>> {
        self.row(
            "SELECT authorization, ready_session_hash FROM signin_flows
             WHERE token_hash = ? AND expires_at > ?",
            &[hash.into(), epoch(now())],
        )
        .await
    }

    pub async fn finish_flow(&self, flow: &str, session: &str) -> Result<Option<String>> {
        self.scalar(
            "DELETE FROM signin_flows WHERE token_hash = ? AND ready_session_hash = ?
             AND authorization IS NOT NULL AND expires_at > ? RETURNING authorization",
            &[flow.into(), session.into(), epoch(now())],
            "authorization",
        )
        .await
    }

    pub async fn create_magic(&self, flow: &str, email: &str) -> Result<Option<String>> {
        let time = now();
        let quota = self
            .scalar::<u32>(
                "INSERT INTO email_limits VALUES (?, 1)
                 ON CONFLICT(window) DO UPDATE SET attempts = attempts + 1
                 WHERE attempts < 5 RETURNING attempts",
                &[epoch(time / EMAIL_WINDOW)],
                "attempts",
            )
            .await?;
        if quota.is_none() {
            return Ok(None);
        }
        let token = random_token()?;
        self.statement(
            "INSERT INTO magic_links VALUES (?, ?, ?, ?)",
            &[
                digest(&token).into(),
                flow.into(),
                email.into(),
                epoch(time + MAGIC_TTL),
            ],
        )?
        .run()
        .await?;
        Ok(Some(token))
    }

    pub async fn redeem_magic(&self, flow: &str, token: &str) -> Result<Option<String>> {
        self.scalar(
            "DELETE FROM magic_links WHERE token_hash = ? AND flow_hash = ? AND expires_at > ?
             RETURNING email",
            &[digest(token).into(), flow.into(), epoch(now())],
            "email",
        )
        .await
    }

    pub async fn upsert_account(&self, email: &str) -> Result<String> {
        self.scalar(
            "INSERT INTO accounts VALUES (?, ?, ?)
             ON CONFLICT(email) DO UPDATE SET email = excluded.email RETURNING sub",
            &[random_token()?.into(), email.into(), epoch(now())],
            "sub",
        )
        .await?
        .ok_or_else(|| worker::Error::RustError("account insert returned no subject".into()))
    }

    pub async fn credential_ids(&self, sub: &str) -> Result<Vec<String>> {
        #[derive(Deserialize)]
        struct Id {
            id: String,
        }

        Ok(self
            .statement("SELECT id FROM passkeys WHERE sub = ?", &[sub.into()])?
            .all()
            .await?
            .results::<Id>()?
            .into_iter()
            .map(|row| row.id)
            .collect())
    }

    pub async fn credential(&self, id: &str, sub: &str) -> Result<Option<Credential>> {
        self.row(
            "SELECT id, public_key, counter FROM passkeys WHERE id = ? AND sub = ?",
            &[id.into(), sub.into()],
        )
        .await
    }

    pub async fn add_credential(
        &self,
        sub: &str,
        session: &str,
        credential: &Credential,
    ) -> Result<bool> {
        let time = now();
        Ok(self
            .scalar::<String>(
                "INSERT INTO passkeys SELECT ?, sub, ?, ?, ? FROM auth_sessions
             WHERE token_hash = ? AND sub = ? AND expires_at > ?
               AND (SELECT COUNT(*) FROM passkeys WHERE sub = ?) < 20
             ON CONFLICT(id) DO NOTHING RETURNING id",
                &[
                    credential.id.as_str().into(),
                    credential.public_key.as_str().into(),
                    credential.counter.into(),
                    epoch(time),
                    session.into(),
                    sub.into(),
                    epoch(time),
                    sub.into(),
                ],
                "id",
            )
            .await?
            .is_some())
    }

    pub async fn update_counter(&self, credential: &Credential, new_counter: u32) -> Result<bool> {
        Ok(self
            .scalar::<String>(
                "UPDATE passkeys SET counter = ? WHERE id = ? AND counter = ? RETURNING id",
                &[
                    new_counter.into(),
                    credential.id.as_str().into(),
                    credential.counter.into(),
                ],
                "id",
            )
            .await?
            .is_some())
    }

    pub async fn challenge(
        &self,
        challenge: &str,
        flow: Option<&str>,
        session: Option<&str>,
    ) -> Result<()> {
        self.statement(
            "INSERT INTO passkey_challenges VALUES (?, ?, ?, ?)",
            &[
                challenge.into(),
                nullable(flow),
                nullable(session),
                epoch(now() + CHALLENGE_TTL),
            ],
        )?
        .run()
        .await?;
        Ok(())
    }

    pub async fn consume_challenge(
        &self,
        challenge: &str,
        flow: Option<&str>,
        session: Option<&str>,
    ) -> Result<bool> {
        Ok(self
            .scalar::<String>(
                "DELETE FROM passkey_challenges WHERE challenge = ? AND flow_hash IS ?
                 AND session_hash IS ? AND expires_at > ? RETURNING challenge",
                &[
                    challenge.into(),
                    nullable(flow),
                    nullable(session),
                    epoch(now()),
                ],
                "challenge",
            )
            .await?
            .is_some())
    }

    pub async fn issue_code(&self, session: &str, auth: &Authorization) -> Result<Option<String>> {
        let token = random_token()?;
        let auth = serde_json::to_string(auth)?;
        let time = now();
        Ok(self
            .scalar::<String>(
                "INSERT INTO authorization_codes
             SELECT ?, token_hash, ?, MIN(expires_at, ?) FROM auth_sessions
             WHERE token_hash = ? AND expires_at > ? RETURNING token_hash",
                &[
                    digest(&token).into(),
                    auth.into(),
                    epoch(time + CODE_TTL),
                    session.into(),
                    epoch(time),
                ],
                "token_hash",
            )
            .await?
            .map(|_| token))
    }

    pub async fn redeem_code(
        &self,
        code: &str,
        client: &str,
        redirect: &str,
        challenge: &str,
    ) -> Result<Option<Grant>> {
        let hash = digest(code);
        let grant = self
            .row(
                "SELECT c.session_hash, c.authorization, s.sub, s.auth_time, s.expires_at
             FROM authorization_codes c JOIN auth_sessions s ON c.session_hash = s.token_hash
             WHERE c.token_hash = ? AND c.expires_at > ?
               AND json_extract(c.authorization, '$.client_id') = ?
               AND json_extract(c.authorization, '$.redirect_uri') = ?
               AND json_extract(c.authorization, '$.challenge') = ?",
                &[
                    hash.as_str().into(),
                    epoch(now()),
                    client.into(),
                    redirect.into(),
                    challenge.into(),
                ],
            )
            .await?;
        let Some(grant) = grant else { return Ok(None) };
        let consumed = self
            .scalar::<String>(
                "DELETE FROM authorization_codes WHERE token_hash = ? AND expires_at > ?
             RETURNING token_hash",
                &[hash.into(), epoch(now())],
                "token_hash",
            )
            .await?;
        Ok(consumed.map(|_| grant))
    }

    pub async fn issue_access_token(&self, grant: &Grant) -> Result<Option<(String, u64)>> {
        let token = random_token()?;
        let time = now();
        let expires_at = grant.expires_at.min(time + TOKEN_TTL);
        Ok(self
            .scalar::<String>(
                "INSERT INTO access_tokens
             SELECT ?, token_hash, ? FROM auth_sessions WHERE token_hash = ? AND expires_at > ?
             RETURNING token_hash",
                &[
                    digest(&token).into(),
                    epoch(expires_at),
                    grant.session_hash.as_str().into(),
                    epoch(time),
                ],
                "token_hash",
            )
            .await?
            .map(|_| (token, expires_at - time)))
    }

    pub async fn userinfo(&self, token: &str) -> Result<Option<String>> {
        let time = now();
        self.scalar(
            "SELECT s.sub FROM access_tokens t JOIN auth_sessions s ON t.session_hash = s.token_hash
             WHERE t.token_hash = ? AND t.expires_at > ? AND s.expires_at > ?",
            &[digest(token).into(), epoch(time), epoch(time)],
            "sub",
        )
        .await
    }

    pub async fn prune(&self) -> Result<()> {
        let time = now();
        self.0
            .batch(vec![
                self.statement(
                    "DELETE FROM auth_sessions WHERE expires_at <= ?",
                    &[epoch(time)],
                )?,
                self.statement(
                    "DELETE FROM signin_flows WHERE expires_at <= ?",
                    &[epoch(time)],
                )?,
                self.statement(
                    "DELETE FROM magic_links WHERE expires_at <= ?",
                    &[epoch(time)],
                )?,
                self.statement(
                    "DELETE FROM passkey_challenges WHERE expires_at <= ?",
                    &[epoch(time)],
                )?,
                self.statement(
                    "DELETE FROM authorization_codes WHERE expires_at <= ?",
                    &[epoch(time)],
                )?,
                self.statement(
                    "DELETE FROM access_tokens WHERE expires_at <= ?",
                    &[epoch(time)],
                )?,
                self.statement(
                    "DELETE FROM email_limits WHERE window < ?",
                    &[epoch(time / EMAIL_WINDOW)],
                )?,
            ])
            .await?
            .into_iter()
            .try_for_each(|result| {
                result
                    .success()
                    .then_some(())
                    .ok_or_else(|| "prune failed".into())
            })
    }
}

fn epoch(value: u64) -> JsValue {
    JsValue::from_f64(value as f64)
}

fn nullable(value: Option<&str>) -> JsValue {
    value.map_or(JsValue::NULL, JsValue::from_str)
}
