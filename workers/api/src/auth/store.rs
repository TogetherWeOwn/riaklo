use serde::{Deserialize, Serialize};
use worker::{wasm_bindgen::JsValue, D1Database, D1PreparedStatement, Result};

use super::mail::MailSession;
use super::protocol::{digest, Authorization, CODE_TTL, TOKEN_TTL};
use super::{now, random_token};

pub(super) const FLOW_TTL: u64 = 20 * 60;
pub(super) const SESSION_TTL: u64 = 7 * 24 * 60 * 60;
const MAGIC_TTL: u64 = 10 * 60;
const CHALLENGE_TTL: u64 = 5 * 60;
const EMAIL_WINDOW: u64 = 10 * 60;
const SEEN_INTERVAL: u64 = 5 * 60;

#[derive(Deserialize)]
pub(super) struct Session {
    pub sub: String,
    pub email: String,
    pub auth_time: u64,
}

#[derive(Deserialize, Serialize)]
pub(super) struct SessionDetails {
    pub id: String,
    pub device: String,
    pub created_at: u64,
    pub last_seen_at: u64,
    #[serde(deserialize_with = "sqlite_bool")]
    pub current: bool,
}

fn sqlite_bool<'de, D: serde::Deserializer<'de>>(input: D) -> std::result::Result<bool, D::Error> {
    Ok(u8::deserialize(input)? != 0)
}

#[derive(Deserialize)]
pub(super) struct Flow {
    pub authorization: Option<String>,
    pub ready_session_hash: Option<String>,
}

/// Why a sign-in link could not be redeemed.
pub(super) enum LinkFailure {
    /// The link is unknown: already used, replaced by cleanup, or never issued.
    Used,
    Expired,
    /// The link exists, but this browser did not request it.
    OtherBrowser,
    /// This browser requested it, but the sign-in page has expired or finished.
    SigninExpired,
}

impl LinkFailure {
    pub(super) fn code(&self) -> &'static str {
        match self {
            Self::Used => "link_used",
            Self::Expired => "link_expired",
            Self::OtherBrowser => "wrong_browser",
            Self::SigninExpired => "signin_expired",
        }
    }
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

#[derive(Serialize)]
pub(super) struct Tokens {
    pub access_token: String,
    pub expires_in: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub refresh_token: Option<String>,
}

pub(super) struct Store(pub D1Database);

impl Store {
    pub(super) fn statement(&self, sql: &str, values: &[JsValue]) -> Result<D1PreparedStatement> {
        self.0.prepare(sql).bind(values)
    }

    pub(super) async fn row<T: for<'a> Deserialize<'a>>(
        &self,
        sql: &str,
        values: &[JsValue],
    ) -> Result<Option<T>> {
        self.statement(sql, values)?.first(None).await
    }

    pub(super) async fn scalar<T: for<'a> Deserialize<'a>>(
        &self,
        sql: &str,
        values: &[JsValue],
        column: &str,
    ) -> Result<Option<T>> {
        self.statement(sql, values)?.first(Some(column)).await
    }

    pub async fn session(&self, hash: &str) -> Result<Option<Session>> {
        let time = now();
        let results = self
            .0
            .batch(vec![
            self.touch_session(hash, time)?,
            self.statement(
                "SELECT s.sub, a.email, s.auth_time FROM auth_sessions s JOIN accounts a USING (sub)
                 WHERE s.token_hash = ?1 AND s.expires_at > ?2
                   AND NOT EXISTS (SELECT 1 FROM account_closure_windows c WHERE c.sub = s.sub AND c.delete_after <= ?2)",
                &[hash.into(), epoch(time)],
            )?,
        ])
            .await?;
        Ok(results[1].results::<Session>()?.into_iter().next())
    }

    fn touch_session(&self, hash: &str, time: u64) -> Result<D1PreparedStatement> {
        self.statement(
            "INSERT INTO session_details (session_hash, id, last_seen_at)
             SELECT token_hash, lower(hex(randomblob(16))), ? FROM auth_sessions
             WHERE token_hash = ? AND expires_at > ?
             ON CONFLICT(session_hash) DO UPDATE SET last_seen_at = excluded.last_seen_at
             WHERE session_details.last_seen_at <= ?",
            &[
                epoch(time),
                hash.into(),
                epoch(time),
                epoch(time.saturating_sub(SEEN_INTERVAL)),
            ],
        )
    }

    pub async fn active_sessions(&self, hash: &str) -> Result<Vec<SessionDetails>> {
        let time = now();
        let results = self.0.batch(vec![
            self.touch_session(hash, time)?,
            // The previous Worker can still sign in while the migration rolls out.
            self.statement(
                "INSERT INTO session_details (session_hash, id, last_seen_at)
                 SELECT s.token_hash, lower(hex(randomblob(16))), s.auth_time
                 FROM auth_sessions s LEFT JOIN session_details d ON d.session_hash = s.token_hash
                 WHERE s.sub = (SELECT sub FROM auth_sessions WHERE token_hash = ? AND expires_at > ?)
                   AND s.expires_at > ? AND d.session_hash IS NULL",
                &[hash.into(), epoch(time), epoch(time)],
            )?,
            self.statement(
                "SELECT d.id, d.device, s.auth_time AS created_at, d.last_seen_at,
                        (s.token_hash = ?) AS current
                 FROM auth_sessions s JOIN session_details d ON d.session_hash = s.token_hash
                 WHERE s.sub = (SELECT sub FROM auth_sessions WHERE token_hash = ? AND expires_at > ?)
                   AND s.expires_at > ?
                 ORDER BY current DESC, d.last_seen_at DESC, d.id",
                &[hash.into(), hash.into(), epoch(time), epoch(time)],
            )?,
        ]).await?;
        results[2].results()
    }

    pub async fn revoke_session(&self, caller: &str, id: &str) -> Result<Option<String>> {
        let time = epoch(now());
        self.scalar(
            "DELETE FROM auth_sessions
             WHERE sub = (SELECT sub FROM auth_sessions WHERE token_hash = ? AND expires_at > ?)
               AND token_hash = (SELECT session_hash FROM session_details WHERE id = ?)
               AND expires_at > ? RETURNING token_hash",
            &[caller.into(), time.clone(), id.into(), time],
            "token_hash",
        )
        .await
    }

    pub async fn revoke_all_sessions(&self, caller: &str) -> Result<bool> {
        // Materialize the initiating account before deleting any row, including its calling session.
        let time = epoch(now());
        let results = self
            .0
            .batch(vec![
                self.statement(
                    "INSERT INTO account_profile_versions (sub, credential_epoch)
                 SELECT sub, 2 FROM auth_sessions WHERE token_hash = ? AND expires_at > ?
                 ON CONFLICT(sub) DO UPDATE SET credential_epoch = credential_epoch + 1",
                    &[caller.into(), time.clone()],
                )?,
                self.statement(
                    "WITH member AS MATERIALIZED
                 (SELECT sub FROM auth_sessions WHERE token_hash = ? AND expires_at > ?)
                 DELETE FROM auth_sessions WHERE sub = (SELECT sub FROM member)",
                    &[caller.into(), time],
                )?,
            ])
            .await?;
        Ok(results[1]
            .meta()?
            .and_then(|meta| meta.changes)
            .is_some_and(|count| count > 0))
    }

    pub async fn start_session(
        &self,
        sub: &str,
        previous: Option<&str>,
        flow: &str,
        device: &str,
    ) -> Result<Option<String>> {
        let session = random_token()?;
        let hash = digest(&session);
        let auth_time = now();
        // Repoint the pending authorization before deleting the old session, which can
        // cascade to other flows, challenges and bearer tokens held by that session.
        let results = self.0.batch(vec![
            self.statement(
                "INSERT INTO auth_sessions
                 SELECT ?1, a.sub, ?3, ?4 FROM signin_flows f JOIN accounts a ON a.sub = ?2
                 WHERE f.token_hash = ?5 AND f.expires_at > ?6 AND f.ready_session_hash IS NULL
                 RETURNING token_hash",
                &[hash.as_str().into(), sub.into(), epoch(auth_time), epoch(auth_time + SESSION_TTL),
                  flow.into(), epoch(auth_time)],
            )?,
            self.statement(
                "INSERT INTO session_details (session_hash, id, device, last_seen_at)
                 SELECT token_hash, lower(hex(randomblob(16))), ?, auth_time FROM auth_sessions
                 WHERE token_hash = ?",
                &[device.into(), hash.as_str().into()],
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
        Ok((!results[0].results::<serde_json::Value>()?.is_empty()).then_some(session))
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

    pub async fn magic_email(&self, flow: &str, token: &str) -> Result<Option<String>> {
        self.scalar::<String>(
            "SELECT email FROM magic_links WHERE token_hash = ? AND flow_hash = ? AND expires_at > ?",
            &[digest(token).into(), flow.into(), epoch(now())],
            "email",
        )
        .await
    }

    pub async fn redeem_magic(
        &self,
        flow: &str,
        token: &str,
        email: &str,
        terms_version: &str,
    ) -> Result<Option<String>> {
        let valid_link = "token_hash = ?1 AND flow_hash = ?2 AND email = ?3 AND expires_at > ?4
                          AND EXISTS (SELECT 1 FROM signin_flows WHERE token_hash = ?2
                                      AND expires_at > ?4 AND ready_session_hash IS NULL)";
        let link = [
            digest(token).into(),
            flow.into(),
            email.into(),
            epoch(now()),
        ];
        let mut create = link.to_vec();
        create.push(random_token()?.into());
        let mut accept = link.to_vec();
        accept.push(terms_version.into());
        // Consume the link in the same transaction that creates the identity and
        // records assent. An erasure cannot interleave and revive a redeemed link.
        let results =
            self.0
                .batch(vec![
            self.statement(
                &format!("INSERT INTO accounts (sub, email, created_at)
                          SELECT ?5, email, ?4 FROM magic_links WHERE {valid_link}
                          ON CONFLICT(email) DO NOTHING"),
                &create,
            )?,
            self.statement(
                &format!("INSERT INTO account_terms_acceptances (sub, terms_version, accepted_at)
                          SELECT a.sub, ?5, ?4 FROM accounts a WHERE a.email = ?3
                          AND EXISTS (SELECT 1 FROM magic_links WHERE {valid_link})
                          AND NOT EXISTS (SELECT 1 FROM account_closures WHERE sub = a.sub)
                          AND NOT EXISTS (SELECT 1 FROM account_closure_windows w
                                          WHERE w.sub = a.sub AND w.delete_after <= ?4)
                          ON CONFLICT(sub, terms_version) DO NOTHING"),
                &accept,
            )?,
            self.statement(
                &format!("DELETE FROM magic_links WHERE {valid_link}
                          RETURNING (SELECT sub FROM accounts WHERE email = ?3) AS sub"),
                &link,
            )?,
        ])
                .await?;
        #[derive(Deserialize)]
        struct Subject {
            sub: String,
        }
        Ok(results[2]
            .results::<Subject>()?
            .into_iter()
            .next()
            .map(|row| row.sub))
    }

    /// Explains why a link did not redeem. Only a holder of the link's secret
    /// can reach this, so naming the cause leaks nothing an attacker can use.
    pub async fn link_failure(&self, flow: Option<&str>, token: &str) -> Result<LinkFailure> {
        #[derive(Deserialize)]
        struct Link {
            flow_hash: String,
            expires_at: u64,
        }
        let link = self
            .row::<Link>(
                "SELECT flow_hash, expires_at FROM magic_links WHERE token_hash = ?",
                &[digest(token).into()],
            )
            .await?;
        Ok(match link {
            None => LinkFailure::Used,
            Some(link) if link.expires_at <= now() => LinkFailure::Expired,
            Some(link) if flow == Some(link.flow_hash.as_str()) => LinkFailure::SigninExpired,
            Some(_) => LinkFailure::OtherBrowser,
        })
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
        let results = self
            .0
            .batch(vec![
                self.touch_session(session, time)?,
                self.statement(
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
                )?,
            ])
            .await?;
        Ok((!results[1].results::<serde_json::Value>()?.is_empty()).then_some(token))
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

    pub async fn issue_tokens(
        &self,
        grant: &Grant,
        client_id: &str,
        allow_refresh: bool,
        mail: bool,
    ) -> Result<Option<(Tokens, Option<MailSession>)>> {
        let token = random_token()?;
        let token_hash = digest(&token);
        let refresh = allow_refresh.then(random_token).transpose()?;
        let time = now();
        let expires_at = grant.expires_at.min(time + TOKEN_TTL);
        let mut statements = vec![
            self.touch_session(&grant.session_hash, time)?,
            self.statement(
                "INSERT INTO access_tokens
                 SELECT ?, token_hash, ? FROM auth_sessions WHERE token_hash = ? AND expires_at > ?",
                &[
                    token_hash.as_str().into(),
                    epoch(expires_at),
                    grant.session_hash.as_str().into(),
                    epoch(time),
                ],
            )?,
        ];
        if let Some(refresh) = &refresh {
            let hash = digest(refresh);
            statements.push(self.statement(
                "INSERT INTO refresh_tokens (token_hash, session_hash, client_id, family)
                 SELECT ?, token_hash, ?, ? FROM auth_sessions WHERE token_hash = ? AND expires_at > ?",
                &[hash.as_str().into(), client_id.into(), hash.into(),
                  grant.session_hash.as_str().into(), epoch(time)],
            )?);
        }
        if mail {
            statements.extend([
                self.statement(
                    "INSERT INTO mail_sessions (session_hash)
                     SELECT session_hash FROM access_tokens WHERE token_hash = ?
                     ON CONFLICT DO NOTHING",
                    &[token_hash.as_str().into()],
                )?,
                self.statement(
                    "INSERT INTO mail_access_tokens (token_hash)
                     SELECT token_hash FROM access_tokens WHERE token_hash = ?",
                    &[token_hash.into()],
                )?,
                self.statement(
                    "SELECT * FROM mail_session_profiles WHERE session_hash = ? AND expires_at > ?",
                    &[grant.session_hash.as_str().into(), epoch(time)],
                )?,
            ]);
        }
        let results = self.0.batch(statements).await?;
        if results[1].meta()?.and_then(|meta| meta.changes) != Some(1) {
            return Ok(None);
        }
        let profile = if mail {
            let profile = results
                .last()
                .expect("mail profile lookup")
                .results()?
                .into_iter()
                .next();
            if profile.is_none() {
                return Err(worker::Error::RustError(
                    "Missing Mail session profile".into(),
                ));
            }
            profile
        } else {
            None
        };
        Ok(Some((
            Tokens {
                access_token: token,
                expires_in: expires_at - time,
                refresh_token: refresh,
            },
            profile,
        )))
    }

    pub async fn rotate_refresh(&self, token: &str, client_id: &str) -> Result<Option<Tokens>> {
        let old = digest(token);
        let refresh = random_token()?;
        let next = digest(&refresh);
        let access = random_token()?;
        let hash = digest(&access);
        let time = now();
        let results = self
            .0
            .batch(vec![
                self.statement(
                    "UPDATE refresh_tokens SET rotated_to = ?
                 WHERE token_hash = ? AND client_id = ? AND rotated_to IS NULL
                   AND session_hash IN (SELECT token_hash FROM auth_sessions WHERE expires_at > ?)",
                    &[
                        next.as_str().into(),
                        old.as_str().into(),
                        client_id.into(),
                        epoch(time),
                    ],
                )?,
                // Replay of a consumed token invalidates that client's entire refresh family.
                self.statement(
                    "DELETE FROM refresh_tokens WHERE family = (
                    SELECT family FROM refresh_tokens
                    WHERE token_hash = ? AND client_id = ? AND rotated_to <> ?
                 )",
                    &[old.as_str().into(), client_id.into(), next.as_str().into()],
                )?,
                self.statement(
                    "INSERT INTO refresh_tokens (token_hash, session_hash, client_id, family)
                 SELECT rotated_to, session_hash, client_id, family FROM refresh_tokens
                 WHERE token_hash = ? AND rotated_to = ?",
                    &[old.into(), next.as_str().into()],
                )?,
                self.statement(
                    "INSERT INTO access_tokens
                 SELECT ?, s.token_hash, MIN(s.expires_at, ?) FROM refresh_tokens r
                 JOIN auth_sessions s ON r.session_hash = s.token_hash WHERE r.token_hash = ?
                 RETURNING expires_at",
                    &[hash.into(), epoch(time + TOKEN_TTL), next.as_str().into()],
                )?,
                self.statement(
                    "UPDATE session_details SET last_seen_at = ? WHERE last_seen_at <= ?
                 AND session_hash = (SELECT session_hash FROM refresh_tokens WHERE token_hash = ?)",
                    &[
                        epoch(time),
                        epoch(time.saturating_sub(SEEN_INTERVAL)),
                        next.into(),
                    ],
                )?,
            ])
            .await?;
        #[derive(Deserialize)]
        struct Expiry {
            expires_at: u64,
        }
        Ok(results[3]
            .results::<Expiry>()?
            .into_iter()
            .next()
            .map(|row| Tokens {
                access_token: access,
                expires_in: row.expires_at - time,
                refresh_token: Some(refresh),
            }))
    }

    pub async fn userinfo(&self, token: &str) -> Result<Option<String>> {
        let time = now();
        let hash = digest(token);
        let results = self.0.batch(vec![
            self.statement(
                "INSERT INTO session_details (session_hash, id, last_seen_at)
                 SELECT s.token_hash, lower(hex(randomblob(16))), ?
                 FROM access_tokens t JOIN auth_sessions s ON t.session_hash = s.token_hash
                 WHERE t.token_hash = ? AND t.expires_at > ? AND s.expires_at > ?
                   AND NOT EXISTS (SELECT 1 FROM mail_access_tokens m WHERE m.token_hash = t.token_hash)
                 ON CONFLICT(session_hash) DO UPDATE SET last_seen_at = excluded.last_seen_at
                 WHERE session_details.last_seen_at <= ?",
                &[epoch(time), hash.as_str().into(), epoch(time), epoch(time), epoch(time.saturating_sub(SEEN_INTERVAL))],
            )?,
            self.statement(
                "SELECT s.sub FROM access_tokens t JOIN auth_sessions s ON t.session_hash = s.token_hash
                 WHERE t.token_hash = ?1 AND t.expires_at > ?2 AND s.expires_at > ?3
                   AND NOT EXISTS (SELECT 1 FROM account_closure_windows c WHERE c.sub = s.sub AND c.delete_after <= ?3)
                   AND NOT EXISTS (SELECT 1 FROM mail_access_tokens m WHERE m.token_hash = t.token_hash)",
                &[hash.into(), epoch(time), epoch(time)],
            )?,
        ]).await?;
        #[derive(Deserialize)]
        struct Subject {
            sub: String,
        }
        Ok(results[1]
            .results::<Subject>()?
            .into_iter()
            .next()
            .map(|row| row.sub))
    }

    /// Resolve an app's bearer token and any account closure deadline in one D1 round trip.
    /// The deadline may still lie in the future; the caller decides whether it has passed.
    pub async fn account_session(&self, token: &str) -> Result<Option<(String, Option<u64>)>> {
        let time = now();
        let hash = digest(token);
        let results = self.0.batch(vec![
            self.statement(
                "INSERT INTO session_details (session_hash, id, last_seen_at)
                 SELECT s.token_hash, lower(hex(randomblob(16))), ?
                 FROM access_tokens t JOIN auth_sessions s ON t.session_hash = s.token_hash
                 WHERE t.token_hash = ? AND t.expires_at > ? AND s.expires_at > ?
                   AND NOT EXISTS (SELECT 1 FROM mail_access_tokens m WHERE m.token_hash = t.token_hash)
                 ON CONFLICT(session_hash) DO UPDATE SET last_seen_at = excluded.last_seen_at
                 WHERE session_details.last_seen_at <= ?",
                &[epoch(time), hash.as_str().into(), epoch(time), epoch(time), epoch(time.saturating_sub(SEEN_INTERVAL))],
            )?,
            self.statement(
                "SELECT s.sub, (
                     SELECT delete_after FROM account_closure_windows WHERE sub = s.sub
                     UNION ALL SELECT closed_at FROM account_closures WHERE sub = s.sub LIMIT 1
                   ) AS delete_after
                 FROM access_tokens t JOIN auth_sessions s ON t.session_hash = s.token_hash
                 WHERE t.token_hash = ?1 AND t.expires_at > ?2 AND s.expires_at > ?2
                   AND NOT EXISTS (SELECT 1 FROM mail_access_tokens m WHERE m.token_hash = t.token_hash)",
                &[hash.into(), epoch(time)],
            )?,
        ]).await?;
        #[derive(Deserialize)]
        struct Account {
            sub: String,
            delete_after: Option<u64>,
        }
        Ok(results[1]
            .results::<Account>()?
            .into_iter()
            .next()
            .map(|row| (row.sub, row.delete_after)))
    }

    pub async fn prune(&self) -> Result<()> {
        let time = now();
        self.0
            .batch(vec![
                self.statement(
                    "INSERT INTO account_closures (id, sub, closed_at)
                     SELECT id, sub, delete_after FROM account_closure_windows
                     WHERE delete_after <= ? ORDER BY delete_after, id LIMIT 50",
                    &[epoch(time)],
                )?,
                self.statement(
                    "INSERT INTO account_closure_deliveries (closure_id, client_id)
                     SELECT d.closure_id, d.client_id FROM account_closure_window_deliveries d
                     JOIN account_closures c ON c.id = d.closure_id",
                    &[],
                )?,
                self.statement(
                    "DELETE FROM auth_sessions WHERE expires_at <= ?
                     OR sub IN (SELECT w.sub FROM account_closure_windows w JOIN account_closures c ON c.id = w.id)",
                    &[epoch(time)],
                )?,
                self.statement(
                    "DELETE FROM account_closure_windows WHERE id IN (SELECT id FROM account_closures)",
                    &[],
                )?,
                self.statement(
                    "DELETE FROM accounts WHERE sub IN (
                       SELECT c.sub FROM account_closures c JOIN accounts a USING (sub)
                       WHERE c.closed_at <= ? ORDER BY c.closed_at, c.id LIMIT 50
                     )",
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
                self.statement(
                    "DELETE FROM mail_logout_events WHERE discard_at <= ?",
                    &[epoch(time)],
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

pub(super) fn epoch(value: u64) -> JsValue {
    JsValue::from_f64(value as f64)
}

fn nullable(value: Option<&str>) -> JsValue {
    value.map_or(JsValue::NULL, JsValue::from_str)
}
