//! Response defaults and Cloudflare rate-limit keys for suite Workers.

pub const RESPONSE_HEADERS: [(&str, &str); 5] = [
    ("Strict-Transport-Security", "max-age=31536000"),
    ("X-Frame-Options", "DENY"),
    ("X-Content-Type-Options", "nosniff"),
    (
        "Permissions-Policy",
        "camera=(), geolocation=(), microphone=()",
    ),
    ("Referrer-Policy", "same-origin"),
];

pub const LOCKED_CSP: &str =
    "default-src 'none'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'none'";

/// Keep missing addresses in one bounded bucket. Use the address that
/// Cloudflare attaches at ingress, never a caller's forwarded-for list.
pub fn rate_limit_key(scope: &str, connecting_ip: Option<&str>) -> String {
    let address = connecting_ip
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or("unknown");
    format!("{scope}:{address}")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rate_limit_keys_scope_the_ingress_address() {
        for (scope, address, key) in [
            ("signin", Some("192.0.2.1"), "signin:192.0.2.1"),
            ("token", Some(" 2001:db8::1 "), "token:2001:db8::1"),
            ("signin", None, "signin:unknown"),
            ("signin", Some(" "), "signin:unknown"),
        ] {
            assert_eq!(rate_limit_key(scope, address), key);
        }
    }
}
