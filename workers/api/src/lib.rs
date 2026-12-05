mod auth;
mod billing;
mod cost_report;
#[cfg(target_arch = "wasm32")]
mod multipart_retention;

use suite_core::edge_security::{LOCKED_CSP, RESPONSE_HEADERS};
use worker::{
    js_sys::{futures::JsFuture, Promise},
    wasm_bindgen::{prelude::wasm_bindgen, JsValue},
    *,
};

#[wasm_bindgen(inline_js = "
export function logRequestId(ctx, requestId, serverError) {
    return ctx.exports.default.writeRequestId(requestId, serverError);
}
")]
extern "C" {
    #[wasm_bindgen(catch, js_name = logRequestId)]
    fn log_request_id(
        ctx: &worker_sys::Context,
        request_id: &str,
        server_error: bool,
    ) -> std::result::Result<Promise, JsValue>;
}

#[wasm_bindgen(js_name = writeRequestId)]
pub async fn write_request_id(request_id: String, server_error: bool) {
    if request_id.len() != 32 || !request_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return;
    }
    if server_error {
        console_error!("{request_id}");
    } else {
        console_log!("{request_id}");
    }
}

#[event(fetch)]
async fn fetch(req: Request, env: Env, ctx: Context) -> Result<Response> {
    let request_id = request_id()?;
    let mut response = match serve(req, &env, &ctx, &request_id).await {
        Ok(response) => response,
        Err(_) => request_error("The service is temporarily unavailable.", 503, &request_id)?,
    };
    let status = response.status_code();
    if status >= 400 {
        // The loopback RPC receives only the ID and severity. A console log made
        // in the fetch handler also gets the inbound request URL in its metadata.
        if let Ok(log) = log_request_id(ctx.as_ref(), &request_id, status >= 500) {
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
