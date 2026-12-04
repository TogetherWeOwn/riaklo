use worker::*;

#[event(fetch)]
async fn fetch(req: Request, env: Env, _ctx: Context) -> Result<Response> {
    let app = env
        .var("APP_NAME")
        .map(|v| v.to_string())
        .unwrap_or_default();
    let sha = env
        .var("GIT_SHA")
        .map(|v| v.to_string())
        .unwrap_or_default();
    match req.path().as_str() {
        "/health" => {
            let mut r = Response::ok(suite_core::health_body(&app, &sha))?;
            r.headers_mut().set("content-type", "application/json")?;
            Ok(r)
        }
        _ => Response::error("not found", 404),
    }
}
