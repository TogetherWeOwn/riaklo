mod auth;

use worker::*;

#[event(fetch)]
async fn fetch(req: Request, env: Env, _ctx: Context) -> Result<Response> {
    let request_id = req
        .headers()
        .get("CF-Ray")?
        .filter(|value| {
            value.len() <= 64
                && value
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        })
        .unwrap_or(auth::random_token()?);
    let response = if req.path() == "/health" {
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
        response
    } else {
        auth::serve(req, &env, &request_id).await?
    };
    response.headers().set("X-Request-ID", &request_id)?;
    response.headers().set("Cache-Control", "no-store")?;
    response.headers().set("Referrer-Policy", "same-origin")?;
    response
        .headers()
        .set("X-Content-Type-Options", "nosniff")?;
    Ok(response)
}

#[event(scheduled)]
async fn scheduled(_event: ScheduledEvent, env: Env, _ctx: ScheduleContext) {
    auth::prune(env).await;
}
