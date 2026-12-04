use crate::{Transport, TransportError};
use http::{Request, Response};
use worker::{js_sys::Uint8Array, CacheMode, Fetch, Headers, Method, RequestInit, RequestRedirect};

/// Sends signed requests using the Workers Fetch API.
///
/// The Worker needs compatibility date 2024-11-11 or later, or the
/// `cache_option_enabled` flag, for the Fetch `no-store` cache mode.
#[derive(Clone, Copy, Default)]
pub struct WorkersTransport;

impl Transport for WorkersTransport {
    async fn send(&self, request: Request<Vec<u8>>) -> Result<Response<Vec<u8>>, TransportError> {
        let (parts, body) = request.into_parts();
        let headers = Headers::new();
        for (name, value) in &parts.headers {
            headers
                .append(name.as_str(), value.to_str().map_err(|_| TransportError)?)
                .map_err(|_| TransportError)?;
        }

        let method = match parts.method {
            http::Method::GET => Method::Get,
            http::Method::HEAD => Method::Head,
            http::Method::PUT => Method::Put,
            http::Method::POST => Method::Post,
            http::Method::DELETE => Method::Delete,
            _ => return Err(TransportError),
        };
        let mut init = RequestInit::new();
        if matches!(method, Method::Put | Method::Post) {
            init.with_body(Some(Uint8Array::from(body.as_slice()).into()));
        }
        drop(body);
        init.with_method(method)
            .with_headers(headers)
            .with_cache(CacheMode::NoStore)
            .with_redirect(RequestRedirect::Manual);
        let request = worker::Request::new_with_init(&parts.uri.to_string(), &init)
            .map_err(|_| TransportError)?;
        drop(init);
        let mut response = Fetch::Request(request)
            .send()
            .await
            .map_err(|_| TransportError)?;
        let mut result = Response::builder().status(response.status_code());
        for (name, value) in response.headers().entries() {
            result = result.header(name, value);
        }
        result
            .body(response.bytes().await.map_err(|_| TransportError)?)
            .map_err(|_| TransportError)
    }
}
