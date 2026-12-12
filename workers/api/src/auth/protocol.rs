use std::collections::{BTreeMap, HashSet};

use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use p256::ecdsa::{
    signature::{Signer, Verifier},
    Signature, SigningKey,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use url::Url;

pub(super) const CODE_TTL: u64 = 120;
pub(super) const TOKEN_TTL: u64 = 300;

pub(super) type Params = BTreeMap<String, String>;

pub(super) fn parameters(input: &str) -> Option<Params> {
    if input.len() > 8192 {
        return None;
    }
    let mut params = Params::new();
    for (key, value) in url::form_urlencoded::parse(input.as_bytes()) {
        if params
            .insert(key.into_owned(), value.into_owned())
            .is_some()
        {
            return None;
        }
    }
    Some(params)
}

pub(super) fn digest(value: &str) -> String {
    URL_SAFE_NO_PAD.encode(Sha256::digest(value.as_bytes()))
}

pub(super) fn token_shape(value: &str) -> bool {
    value.len() == 43 && URL_SAFE_NO_PAD.decode(value).is_ok()
}

pub(super) fn verifier_shape(value: &str) -> bool {
    (43..=128).contains(&value.len())
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-._~".contains(&b))
}

pub(super) fn bounded(value: &str) -> bool {
    !value.is_empty() && value.len() <= 512 && !value.chars().any(char::is_control)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Client {
    pub id: String,
    pub name: String,
    pub redirect_uris: Vec<String>,
    #[serde(default)]
    pub post_logout_redirect_uris: Vec<String>,
    #[serde(default)]
    pub allow_refresh: bool,
}

#[derive(Clone, Copy)]
pub(super) struct Registered<'a>(&'a str);

impl Client {
    pub fn redirect(&self, uri: &str) -> Option<Registered<'_>> {
        self.redirect_uris
            .iter()
            .find(|allowed| *allowed == uri)
            .map(|allowed| Registered(allowed))
    }

    pub fn post_logout_redirect(&self, uri: &str) -> Option<Registered<'_>> {
        self.post_logout_redirect_uris
            .iter()
            .find(|allowed| *allowed == uri)
            .map(|allowed| Registered(allowed))
    }
}

pub(super) fn issuer(value: &str) -> Option<Url> {
    let url = Url::parse(value).ok()?;
    (url.scheme() == "https" && url.origin().ascii_serialization() == value).then_some(url)
}

pub(super) fn valid_clients(clients: &[Client]) -> bool {
    let mut ids = HashSet::new();
    !clients.is_empty()
        && clients.iter().all(|client| {
            bounded(&client.id)
                && bounded(&client.name)
                && ids.insert(&client.id)
                && !client.redirect_uris.is_empty()
                && client
                    .redirect_uris
                    .iter()
                    .chain(&client.post_logout_redirect_uris)
                    .all(|value| {
                        Url::parse(value).is_ok_and(|url| {
                            url.fragment().is_none()
                                && url.username().is_empty()
                                && url.password().is_none()
                                && (url.scheme() == "https"
                                    || (url.scheme() == "http"
                                        && matches!(
                                            url.host_str(),
                                            Some("localhost" | "127.0.0.1" | "[::1]")
                                        )))
                                && url.host_str().is_some()
                                && !url.query_pairs().any(|(key, _)| {
                                    matches!(
                                        key.as_ref(),
                                        "code" | "state" | "error" | "error_description" | "iss"
                                    )
                                })
                        })
                    })
        })
}

#[derive(Deserialize, Serialize)]
pub(super) struct Authorization {
    pub client_id: String,
    pub redirect_uri: String,
    pub state: Option<String>,
    pub nonce: Option<String>,
    pub challenge: String,
}

pub(super) fn callback(redirect: Registered<'_>, pairs: &[(&str, &str)]) -> url::Url {
    let mut url = Url::parse(redirect.0).expect("registered callback URI");
    if !pairs.is_empty() {
        url.query_pairs_mut().extend_pairs(pairs);
    }
    url
}

pub(super) fn discovery(iss: &str, refresh: bool, mail: bool) -> Value {
    let grants = if refresh {
        &["authorization_code", "refresh_token"][..]
    } else {
        &["authorization_code"][..]
    };
    let mut metadata = json!({
        "issuer": iss,
        "authorization_endpoint": format!("{iss}/authorize"),
        "token_endpoint": format!("{iss}/token"),
        "jwks_uri": format!("{iss}/jwks.json"),
        "userinfo_endpoint": format!("{iss}/userinfo"),
        "end_session_endpoint": format!("{iss}/logout"),
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": grants,
        "scopes_supported": ["openid"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": ["ES256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "authorization_response_iss_parameter_supported": true,
        "claims_supported": ["iss", "sub", "aud", "exp", "iat", "nonce", "auth_time"]
    });
    if mail {
        metadata["scopes_supported"] = json!(["openid", "email"]);
        metadata["backchannel_logout_supported"] = json!(true);
        metadata["backchannel_logout_session_supported"] = json!(true);
        metadata["claims_supported"]
            .as_array_mut()
            .expect("discovery claims")
            .extend(
                [
                    "sid",
                    "email",
                    "email_verified",
                    "email_version",
                    "credential_epoch",
                ]
                .into_iter()
                .map(|name| json!(name)),
            );
    }
    metadata
}

#[derive(Deserialize)]
pub(super) struct LogoutHint {
    pub iss: String,
    pub sub: String,
    pub aud: String,
}

#[derive(Clone)]
pub(super) struct Signing {
    key: SigningKey,
    jwk: Value,
    kid: String,
}

impl Signing {
    pub fn from_secret(secret: &str) -> Option<Self> {
        let bytes = URL_SAFE_NO_PAD.decode(secret).ok()?;
        let key = SigningKey::from_slice(&bytes).ok()?;
        let point = key.verifying_key().to_encoded_point(false);
        let x = URL_SAFE_NO_PAD.encode(point.x()?);
        let y = URL_SAFE_NO_PAD.encode(point.y()?);
        // RFC 7638 canonical member order for an EC key thumbprint.
        let kid = digest(&format!(
            r#"{{"crv":"P-256","kty":"EC","x":"{x}","y":"{y}"}}"#
        ));
        let jwk = json!({
            "kty": "EC", "crv": "P-256", "x": x, "y": y,
            "alg": "ES256", "use": "sig", "kid": kid
        });
        Some(Self { key, jwk, kid })
    }

    pub fn jwks(&self) -> Value {
        json!({ "keys": [&self.jwk] })
    }

    pub fn logout_hint(&self, token: &str) -> Option<LogoutHint> {
        if token.len() > 4096 {
            return None;
        }
        let (message, signature) = token.rsplit_once('.')?;
        let (header, payload) = message.split_once('.')?;
        let signature = Signature::from_slice(&URL_SAFE_NO_PAD.decode(signature).ok()?).ok()?;
        self.key
            .verifying_key()
            .verify(message.as_bytes(), &signature)
            .ok()?;
        let header: Value = serde_json::from_slice(&URL_SAFE_NO_PAD.decode(header).ok()?).ok()?;
        if header["typ"] != "JWT" {
            return None;
        }
        serde_json::from_slice(&URL_SAFE_NO_PAD.decode(payload).ok()?).ok()
    }

    pub fn jwt(&self, typ: &str, claims: &Value) -> String {
        let header = json!({ "alg": "ES256", "kid": &self.kid, "typ": typ });
        let message = format!(
            "{}.{}",
            URL_SAFE_NO_PAD.encode(header.to_string()),
            URL_SAFE_NO_PAD.encode(claims.to_string())
        );
        let signature: Signature = self.key.sign(message.as_bytes());
        format!("{message}.{}", URL_SAFE_NO_PAD.encode(signature.to_bytes()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pkce_matches_rfc_7636_vector() {
        let verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk";
        let challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM";
        assert!(verifier_shape(verifier));
        assert!(token_shape(challenge));
        assert_eq!(digest(verifier), challenge);
    }

    #[test]
    fn duplicate_parameters_are_rejected_after_decoding() {
        assert!(parameters("code=a&co%64e=b").is_none());
    }
}
