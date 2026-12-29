mod auth;
mod billing;
mod cost_report;
#[cfg(target_arch = "wasm32")]
mod multipart_retention;
mod weekly;

use suite_core::edge_security::{LOCKED_CSP, RESPONSE_HEADERS};
use worker::{
    js_sys::{futures::JsFuture, Date, Promise},
    wasm_bindgen::{prelude::wasm_bindgen, JsValue},
    *,
};

#[wasm_bindgen(inline_js = r#"
export function logRequestId(ctx, requestId, serverError) {
    return ctx.exports.default.writeRequestId(requestId, serverError);
}

export function logResponseError(ctx, requestId, status, route, durationMs) {
    return ctx.exports.default.writeRequestId(requestId, status >= 500, status, route, durationMs);
}

export function logMailLogoutFailures(ctx, requestId, failedAttempts) {
    return ctx.exports.default.writeMailLogoutFailures(requestId, failedAttempts);
}

export function emitMailLogoutReport(requestId, failedAttempts, expiredEvents) {
    const fields = {
        message: "Mail logout delivery incomplete",
        requestId,
        failed_attempts: failedAttempts,
        expired_events: expiredEvents,
    };
    if (expiredEvents > 0) {
        console.error(fields);
    } else {
        console.warn(fields);
    }
}

export function emitRequestError(requestId, serverError, status, route, durationMs) {
    const fields = {
        message: "API request returned an error",
        requestId,
        status,
        route,
        duration_ms: durationMs,
    };
    if (serverError) {
        console.error(fields);
    } else {
        console.warn(fields);
    }
}
"#)]
extern "C" {
    #[wasm_bindgen(catch, js_name = logRequestId)]
    fn log_request_id(
        ctx: &worker_sys::Context,
        request_id: &str,
        server_error: bool,
    ) -> std::result::Result<Promise, JsValue>;
    #[wasm_bindgen(catch, js_name = logResponseError)]
    fn log_response_error(
        ctx: &worker_sys::Context,
        request_id: &str,
        status: u16,
        route: &str,
        duration_ms: f64,
    ) -> std::result::Result<Promise, JsValue>;
    #[wasm_bindgen(catch, js_name = logMailLogoutFailures)]
    fn log_mail_logout_failures(
        ctx: &worker_sys::Context,
        request_id: &str,
        failed_attempts: u32,
    ) -> std::result::Result<Promise, JsValue>;
    #[wasm_bindgen(js_name = emitMailLogoutReport)]
    fn emit_mail_logout_report(request_id: &str, failed_attempts: u32, expired_events: u32);
    #[wasm_bindgen(js_name = emitRequestError)]
    fn emit_request_error(
        request_id: &str,
        server_error: bool,
        status: Option<u16>,
        route: Option<String>,
        duration_ms: Option<f64>,
    );
}

#[wasm_bindgen(js_name = writeRequestId)]
pub async fn write_request_id(
    request_id: String,
    server_error: bool,
    status: Option<u16>,
    route: Option<String>,
    duration_ms: Option<f64>,
) {
    if !request_id_shape(&request_id) {
        return;
    }
    let route = route.map(|path| error_route(&path).to_owned());
    emit_request_error(&request_id, server_error, status, route, duration_ms);
}

#[wasm_bindgen(js_name = writeMailLogoutFailures)]
pub async fn write_mail_logout_failures(request_id: String, failed_attempts: u32) {
    if request_id_shape(&request_id) {
        emit_mail_logout_report(&request_id, failed_attempts, 0);
    }
}

fn request_id_shape(value: &str) -> bool {
    value.len() == 32 && value.bytes().all(|byte| byte.is_ascii_hexdigit())
}

fn error_route(path: &str) -> &str {
    match path {
        "/"
        | "/signin"
        | "/signin/email"
        | "/signin/confirm"
        | "/signin/continue"
        | "/authorize"
        | "/token"
        | "/jwks.json"
        | "/userinfo"
        | "/passkeys/register/options"
        | "/passkeys/register/verify"
        | "/passkeys/authenticate/options"
        | "/passkeys/authenticate/verify"
        | "/api/v1/account-session"
        | "/billing/v1/entitlements"
        | "/account/apps"
        | "/account/plan"
        | "/account/plan/manage"
        | "/weekly/v1/events"
        | "/weekly/v1/readout" => path,
        _ => "/:other",
    }
}

#[event(fetch)]
async fn fetch(req: Request, env: Env, ctx: Context) -> Result<Response> {
    let start = Date::now();
    let request_id = request_id()?;
    let path = req.path();
    let mut response = match serve(req, &env, &ctx, &request_id).await {
        Ok(response) => response,
        Err(_) => request_error("The service is temporarily unavailable.", 503, &request_id)?,
    };
    let status = response.status_code();
    if let (Some(metric), Some(recorder)) = (
        weekly::error_metric(status, error_route(&path)),
        weekly::Recorder::new(&env),
    ) {
        recorder.spawn(&ctx, metric, error_route(&path).to_owned());
    }
    if status >= 400 {
        // The loopback keeps the inbound URL out of the log metadata.
        if let Ok(log) = log_response_error(
            ctx.as_ref(),
            &request_id,
            status,
            error_route(&path),
            Date::now() - start,
        ) {
            ctx.wait_until(async move {
                let _ = JsFuture::from(log).await;
            });
        }
    }
    response.headers_mut().set("X-Request-ID", &request_id)?;
    response.headers_mut().set("Cache-Control", "no-store")?;
    let headers = response.headers_mut();
    for (name, value) in RESPONSE_HEADERS {
        if !headers.has(name)? {
            headers.set(name, value)?;
        }
    }
    if !headers.has("Content-Security-Policy")? {
        headers.set("Content-Security-Policy", LOCKED_CSP)?;
    }
    Ok(response)
}

async fn serve(req: Request, env: &Env, ctx: &Context, request_id: &str) -> Result<Response> {
    if !cost_report::mode(env).is_empty() && req.path() != "/health" {
        return request_error("Not found.", 404, request_id);
    }
    if req.path().starts_with("/weekly/") {
        return weekly::serve(req, env, request_id).await;
    }
    if req.path().starts_with("/billing/") {
        return billing::serve(req, env, request_id).await;
    }
    if req.path() != "/health" {
        return auth::serve(req, env, ctx, request_id).await;
    }
    let app = env
        .var("APP_NAME")
        .map(|v| v.to_string())
        .unwrap_or_default();
    let sha = env
        .var("GIT_SHA")
        .map(|v| v.to_string())
        .unwrap_or_default();
    let mut response = Response::ok(suite_core::health_body(&app, &sha))?;
    response
        .headers_mut()
        .set("Content-Type", "application/json")?;
    Ok(response)
}

fn request_error(message: &str, status: u16, request_id: &str) -> Result<Response> {
    Response::error(format!("{message}\nRequest ID {request_id}"), status)
}

fn request_id() -> Result<String> {
    let mut random = [0; 16];
    getrandom::fill(&mut random).map_err(|_| Error::RustError("Request ID unavailable".into()))?;
    Ok(format!("{:032x}", u128::from_be_bytes(random)))
}

#[event(scheduled)]
async fn scheduled(event: ScheduledEvent, env: Env, _ctx: ScheduleContext) {
    let mode = cost_report::mode(&env);
    if !mode.is_empty() {
        let id = request_id().unwrap_or_else(|_| wasm_bindgen::throw_str("Request ID unavailable"));
        if let Err(stage) =
            cost_report::run(&env, &mode, &event.cron(), event.schedule(), &id).await
        {
            console_error!("Cost report failed ({stage}) | request {id}");
            wasm_bindgen::throw_str(&format!("Cost report failed | request {id}"));
        }
        return;
    }
    if billing::reconciliation_cron(&env, &event.cron()) {
        if let Ok(request_id) = request_id() {
            let checked_at = (event.schedule() / 1000.0) as u64;
            if billing::run_reconciliation(&env, checked_at, &request_id)
                .await
                .is_err()
            {
                console_error!("billing_reconciliation_failed {request_id}");
            }
        }
    }
    if weekly::readout_cron(&env, &event.cron()) {
        let now = (event.schedule() / 1000.0) as i64;
        if weekly::run_readout(&env, now).await.is_err() {
            if let Ok(request_id) = request_id() {
                console_error!("weekly_readout_failed {request_id}");
            }
        }
    }
    if auth::prune(&env).await.is_err() {
        if let Ok(request_id) = request_id() {
            console_error!("{request_id}");
        }
    }
    #[cfg(target_arch = "wasm32")]
    let multipart = if env
        .var("MULTIPART_RETENTION_ENABLED")
        .is_ok_and(|value| value.to_string() == "true")
    {
        multipart_retention::run(&env, (event.schedule() / 1000.0) as i64).await
    } else {
        Ok(())
    };
    #[cfg(target_arch = "wasm32")]
    if let Err(stage) = multipart {
        let id = request_id().unwrap_or_else(|_| wasm_bindgen::throw_str("Request ID unavailable"));
        console_error!("Multipart retention failed ({stage}) | request {id}");
        wasm_bindgen::throw_str(&format!("Multipart retention failed | request {id}"));
    }
}

#[cfg(test)]
mod tests {
    use super::error_route;

    #[test]
    fn error_routes_require_an_exact_allowlist_match() {
        assert_eq!(error_route("/account/plan"), "/account/plan");
        for route in crate::weekly::ROUTES {
            assert_eq!(error_route(route), route);
        }
        for path in [
            "/unknown",
            "/account/plan/",
            "/account/plan/account-123",
            "/account/plan?example=123",
        ] {
            assert_eq!(error_route(path), "/:other", "{path}");
        }
    }
}
