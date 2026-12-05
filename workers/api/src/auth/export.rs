use p256::elliptic_curve::subtle::ConstantTimeEq;
use serde_json::json;
use suite_core::billing::AccountId;
use url::Url;
use worker::{
    js_sys::{futures::JsFuture, Array, Date, Promise, JSON},
    wasm_bindgen::{prelude::wasm_bindgen, JsCast, JsValue},
    web_sys, Method, Request, Response, Result,
};

use super::{browser::escape, cookie_hash, digest, form, protocol, Auth, SESSION_COOKIE};

pub(super) const PATH: &str = "/account/export";
pub(super) const COOLDOWN_SECONDS: u32 = 600;
const EXPORT_MS: f64 = 300_000.0;

pub(in crate::auth) async fn prune_limits(env: &worker::Env) -> Result<()> {
    if let Ok(db) = env.d1("ACCOUNTS_DB") {
        db.prepare(include_str!("prune_export_limits.sql"))
            .bind(&[COOLDOWN_SECONDS.into()])?
            .run()
            .await?;
    }
    Ok(())
}

#[wasm_bindgen(module = "/src/auth/export.mjs")]
extern "C" {
    #[wasm_bindgen(catch, js_name = exportArchive)]
    fn export_archive(
        apps: &Array,
        account_id: &str,
        request_id: &str,
        ctx: &worker::worker_sys::Context,
        options: &JsValue,
    ) -> std::result::Result<Promise, JsValue>;
    #[wasm_bindgen(catch, js_name = exportSignInRequest)]
    fn export_sign_in_request(
        service: &JsValue,
        url: &str,
        method: &str,
        cookie: Option<String>,
        deadline: f64,
    ) -> std::result::Result<Promise, JsValue>;
}

struct App {
    origin: Url,
    binding: &'static str,
    download: Url,
    sign_in: &'static str,
    flow_cookie: &'static str,
    session_cookie: &'static str,
}

impl App {
    async fn request(
        &self,
        service: &worker::Fetcher,
        url: &Url,
        method: Method,
        cookie: Option<&str>,
        deadline: f64,
    ) -> Result<Response> {
        let response = JsFuture::from(export_sign_in_request(
            service.as_ref(),
            url.as_str(),
            method.as_ref(),
            cookie.map(str::to_owned),
            deadline,
        )?)
        .await?;
        Ok(response.unchecked_into::<web_sys::Response>().into())
    }

    fn location(&self, response: &Response) -> Result<Url> {
        if response.status_code() != 303 {
            return Err(unavailable());
        }
        let location = response
            .headers()
            .get("Location")?
            .ok_or_else(unavailable)?;
        Ok(self.origin.join(&location)?)
    }
}

impl Auth<'_> {
    pub(super) fn export_allowed(&self, subject: &str) -> bool {
        self.env
            .var("SUITE_EXPORT_ENABLED")
            .is_ok_and(|flag| flag.to_string() == "true")
            && test_zone(&self.settings.origin).is_some()
            && self
                .env
                .var("SUITE_EXPORT_SYNTHETIC_SUBJECTS")
                .is_ok_and(|value| {
                    value
                        .to_string()
                        .split(',')
                        .any(|allowed| protocol::token_shape(allowed) && allowed == subject)
                })
    }

    pub(super) async fn account_export(&self, req: &mut Request) -> Result<Response> {
        let Some(hash) = cookie_hash(req, SESSION_COOKIE)? else {
            return self.page_error("Page not found.", 404);
        };
        let Some(session) = self.db.session(&hash).await? else {
            return self.page_error("Page not found.", 404);
        };
        if !self.export_allowed(&session.sub) {
            return self.page_error("Page not found.", 404);
        }

        let csrf_token = digest(&format!("suite-export:{hash}"));
        if req.method() == Method::Get {
            let [docs, sheets, drive] = self.export_apps()?;
            let privacy_email = self.privacy_email()?;
            return self.page("Content download", &format!(
                r#"<h1>Content download</h1>
<p>Download your Drive files, saved document, and saved spreadsheet as a ZIP with a manifest.</p>
<p>Open manifest.json in the ZIP to see which apps were empty and what was left out if an app was unavailable or the download reached its limit of 2,000 entries, 2 GiB, or five minutes.</p>
<p>If your ZIP tool reports a damaged Drive file, discard that file and use the Drive download.</p>
<p>Use the individual downloads for <a href="{drive}">Drive</a>, <a href="{docs}">Docs</a>, or <a href="{sheets}">Sheets</a> for missing content.</p>
<p>The ZIP excludes account, billing, and support records, old versions, and any formulas that Sheets does not export. The current spreadsheet CSV contains calculated values.</p>
<p>To request missing content or records, email <a href="mailto:{privacy_email}">{privacy_email}</a>. We answer within one month (45 days for US state requests) and may need to confirm your identity.</p>
<p>Keep this page open until the download starts. If it is interrupted, the ZIP filename contains the request ID.</p>
<form method="post" action="{PATH}">
<input type="hidden" name="csrf_token" value="{csrf_token}">
<button type="submit">Download ZIP</button>
</form>
<p><a href="/">Back to your account</a></p>"#,
                drive = escape(drive.download.as_str()),
                docs = escape(docs.download.as_str()),
                sheets = escape(sheets.download.as_str()),
            ));
        }
        if req.headers().get("Origin")?.as_deref() != Some(&self.settings.issuer)
            || !form(req).await?.is_some_and(|fields| {
                fields.len() == 1
                    && fields.get("csrf_token").is_some_and(|token| {
                        bool::from(token.as_bytes().ct_eq(csrf_token.as_bytes()))
                    })
            })
        {
            return self.page_error("Reload the export page and try again.", 403);
        }

        let apps = self.export_apps()?;
        let deadline = Date::now() + EXPORT_MS;
        let options = JSON::parse(
            &json!({
                "deadline": deadline,
                "privacyEmail": self.privacy_email()?,
                "downloads": {
                    "docs": apps[0].download.as_str(),
                    "sheets": apps[1].download.as_str(),
                    "drive": apps[2].download.as_str()
                }
            })
            .to_string(),
        )?;
        // A D1 write acquires the per-member cooldown across locations and sessions.
        let granted = self
            .db
            .scalar::<u32>(
                "INSERT INTO suite_export_limits (sub, retry_after) VALUES (?1, unixepoch() + ?2)
             ON CONFLICT(sub) DO UPDATE SET retry_after = excluded.retry_after
                 WHERE suite_export_limits.retry_after <= unixepoch()
             RETURNING 1 AS granted",
                &[session.sub.as_str().into(), COOLDOWN_SECONDS.into()],
                "granted",
            )
            .await?;
        if granted.is_none() {
            let response = self.page_error(
                "You can start one export every 10 minutes. Try again shortly.",
                429,
            )?;
            response
                .headers()
                .set("Retry-After", &COOLDOWN_SECONDS.to_string())?;
            return Ok(response);
        }

        let connections = Array::new();
        // Authenticate Drive last so its server-side session only exists while downloading.
        for app in &apps {
            let connection = async {
                let service = self.env.service(app.binding)?;
                let cookie = self.export_sign_in(app, &service, &hash, deadline).await?;
                let origin = JsValue::from_str(app.origin.as_str());
                Ok::<_, worker::Error>(Array::of3(service.as_ref(), &origin, &cookie.into()))
            }
            .await;
            connections.push(&connection.map_or(JsValue::NULL, JsValue::from));
        }
        let account = AccountId::from_oidc(&self.settings.issuer, &session.sub);
        let response = JsFuture::from(export_archive(
            &connections,
            account.as_str(),
            self.request_id,
            self.ctx.as_ref(),
            &options,
        )?)
        .await?;
        Ok(response.unchecked_into::<web_sys::Response>().into())
    }

    fn privacy_email(&self) -> Result<String> {
        let address = self.env.var("PRIVACY_EMAIL")?.to_string();
        let (local, domain) = address.split_once('@').ok_or_else(unavailable)?;
        if local.is_empty()
            || !local
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._+-".contains(&b))
            || !domain.contains('.')
            || !domain.split('.').all(|label| {
                !label.is_empty()
                    && label
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'-')
            })
        {
            return Err(unavailable());
        }
        Ok(address)
    }

    fn export_apps(&self) -> Result<[App; 3]> {
        let zone = test_zone(&self.settings.origin).ok_or_else(unavailable)?;
        let app = |binding, config, download, sign_in, flow_cookie, session_cookie| {
            let origin = protocol::issuer(&self.env.var(config)?.to_string())
                .filter(|url| test_zone(url) == Some(zone) && *url != self.settings.origin)
                .ok_or_else(unavailable)?;
            let app = App {
                download: origin.join(download)?,
                origin,
                binding,
                sign_in,
                flow_cookie,
                session_cookie,
            };
            Ok::<_, worker::Error>(app)
        };
        let docs = app(
            "EXPORT_DOCS",
            "EXPORT_DOCS_ORIGIN",
            "/export?format=md",
            "/auth/start",
            "__Host-document-signin",
            "__Host-document-session",
        )?;
        let sheets = app(
            "EXPORT_SHEETS",
            "EXPORT_SHEETS_ORIGIN",
            "/support/export",
            "/auth/start",
            "__Host-sheet-signin",
            "__Host-sheet-session",
        )?;
        let drive = app(
            "EXPORT_DRIVE",
            "EXPORT_DRIVE_ORIGIN",
            "/support/export",
            "/?/signIn",
            "__Host-drive_oidc",
            "__Host-drive_session",
        )?;
        if docs.origin == sheets.origin
            || docs.origin == drive.origin
            || sheets.origin == drive.origin
        {
            return Err(unavailable());
        }
        Ok([docs, sheets, drive])
    }

    async fn export_sign_in(
        &self,
        app: &App,
        service: &worker::Fetcher,
        session_hash: &str,
        deadline: f64,
    ) -> Result<String> {
        let start = app
            .request(
                service,
                &app.origin.join(app.sign_in)?,
                Method::Post,
                None,
                deadline,
            )
            .await?;
        let mut authorize = app.location(&start)?;
        let callback = app.origin.join("/auth/callback")?;
        if authorize.origin() != self.settings.origin.origin()
            || authorize.path() != "/authorize"
            || authorize.fragment().is_some()
            || authorize
                .query_pairs()
                .filter(|(key, _)| key == "redirect_uri")
                .map(|(_, value)| value)
                .ne(std::iter::once(callback.as_str()))
            || authorize.query_pairs().any(|(key, _)| key == "prompt")
        {
            return Err(unavailable());
        }
        let flow = response_cookie(&start, app.flow_cookie)?;
        authorize.query_pairs_mut().append_pair("prompt", "none");
        // Run the issuer's existing authorization path in-process. The core
        // session cookie is never sent over an app service binding.
        let authorized = self
            .authorize_for_session(
                &Request::new(authorize.as_str(), Method::Get)?,
                Some(session_hash),
            )
            .await?;
        let target = app.location(&authorized)?;
        let mut base = target.clone();
        base.set_query(None);
        if base != callback || !target.query_pairs().any(|(key, _)| key == "code") {
            return Err(unavailable());
        }
        let finished = app
            .request(service, &target, Method::Get, Some(&flow), deadline)
            .await?;
        if app.location(&finished)? != app.origin {
            return Err(unavailable());
        }
        response_cookie(&finished, app.session_cookie)
    }
}

fn test_zone(url: &Url) -> Option<&str> {
    let (worker, zone) = url
        .host_str()?
        .strip_suffix(".workers.dev")?
        .split_once('.')?;
    (url.port().is_none() && worker.starts_with("ts-") && !zone.is_empty() && !zone.contains('.'))
        .then_some(zone)
}

fn response_cookie(response: &Response, name: &str) -> Result<String> {
    let cookies = response.headers().get_all("Set-Cookie")?;
    let mut matches = cookies.iter().filter_map(|header| {
        let cookie = header.split(';').next()?;
        let (key, value) = cookie.split_once('=')?;
        (key == name
            && !value.is_empty()
            && value.len() <= 2048
            && value
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b)))
        .then_some(cookie)
    });
    let cookie = matches.next().ok_or_else(unavailable)?;
    if matches.next().is_some() {
        return Err(unavailable());
    }
    Ok(cookie.into())
}

fn unavailable() -> worker::Error {
    worker::Error::RustError("The export service is unavailable".into())
}
