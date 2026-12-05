//! Pure, platform-free core. No Worker or network types here, so everything is unit-tested on the host.

pub mod billing;
pub mod edge_security;
pub mod weekly;

/// Health payload shared by every Worker of this repo.
pub fn health_body(app_name: &str, sha: &str) -> String {
    format!(
        "{{\"ok\":true,\"app\":\"{}\",\"sha\":\"{}\"}}",
        escape(app_name),
        escape(sha)
    )
}

fn escape(s: &str) -> String {
    s.replace('\\', "\\\\").replace('"', "\\\"")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn health_body_is_json() {
        assert_eq!(
            health_body("A", "abc"),
            "{\"ok\":true,\"app\":\"A\",\"sha\":\"abc\"}"
        );
    }

    #[test]
    fn health_body_escapes_quotes() {
        assert_eq!(
            health_body("a\"b", "x"),
            "{\"ok\":true,\"app\":\"a\\\"b\",\"sha\":\"x\"}"
        );
    }
}
