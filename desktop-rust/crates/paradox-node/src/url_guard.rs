//! Strict transport URL validation enforcing TLS outside loopback hosts.

use std::net::IpAddr;

use url::Url;

use crate::error::NodeError;

/// Return `true` only for strict loopback hosts: `localhost`, `127.0.0.0/8`, or `::1`.
pub fn is_loopback_host(host: &str) -> bool {
    let cleaned = host.trim();
    if cleaned.is_empty() {
        return false;
    }
    let lower = cleaned.to_ascii_lowercase();
    let without_dot = lower.strip_suffix('.').unwrap_or(&lower);
    if without_dot == "localhost" {
        return true;
    }
    let unbracketed = cleaned
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(cleaned);
    unbracketed
        .parse::<IpAddr>()
        .map(|ip| ip.is_loopback())
        .unwrap_or(false)
}

/// Return `true` when `url_str` uses plaintext `http://` or `ws://` targeting a loopback host.
pub fn is_insecure_loopback_url(url_str: &str) -> bool {
    let Ok(url) = Url::parse(url_str.trim()) else {
        return false;
    };
    let scheme = url.scheme();
    if scheme != "http" && scheme != "ws" {
        return false;
    }
    url.host_str().map(is_loopback_host).unwrap_or(false)
}

/// Validate a transport URL strictly: allows `https://`/`wss://` anywhere and
/// `http://`/`ws://` strictly on loopback (`127.0.0.1`, `::1`, `localhost`).
pub fn validate_transport_url(url_str: &str) -> Result<Url, NodeError> {
    validate_transport_url_with_opts(url_str, false)
}

/// Validate a transport URL, optionally allowing insecure non-loopback dev mode.
/// Callers must keep `allow_insecure_dev = false` in production.
pub fn validate_transport_url_with_opts(
    url_str: &str,
    allow_insecure_dev: bool,
) -> Result<Url, NodeError> {
    let trimmed = url_str.trim();
    if trimmed.is_empty() {
        return Err(NodeError::InvalidUrl("URL must not be empty".into()));
    }
    let url = Url::parse(trimmed).map_err(|e| NodeError::InvalidUrl(e.to_string()))?;
    let host = url
        .host_str()
        .ok_or_else(|| NodeError::InvalidUrl("URL must include a host".into()))?;
    match url.scheme() {
        "https" | "wss" => Ok(url),
        "http" | "ws" => {
            if is_loopback_host(host) || allow_insecure_dev {
                Ok(url)
            } else {
                Err(NodeError::InsecureTransport(format!(
                    "{}:// is only allowed for loopback hosts (127.0.0.1, ::1, localhost); got host '{host}'",
                    url.scheme()
                )))
            }
        }
        other => Err(NodeError::InvalidUrl(format!(
            "unsupported URL scheme '{other}'; expected https://, wss://, or loopback http:// / ws://"
        ))),
    }
}

/// Convert a validated HTTP(S) or WS(S) base URL into the corresponding `/ws/node` endpoint URL.
pub fn ws_url_from_http(base_url: &str) -> Result<String, NodeError> {
    ws_url_from_http_with_opts(base_url, false)
}

/// Convert a base URL into `/ws/node` with explicit `allow_insecure_dev` control.
pub fn ws_url_from_http_with_opts(
    base_url: &str,
    allow_insecure_dev: bool,
) -> Result<String, NodeError> {
    let mut url = validate_transport_url_with_opts(base_url, allow_insecure_dev)?;
    let ws_scheme = match url.scheme() {
        "https" | "wss" => "wss",
        "http" | "ws" => "ws",
        other => {
            return Err(NodeError::InvalidUrl(format!(
                "unsupported scheme '{other}'"
            )));
        }
    };
    url.set_scheme(ws_scheme)
        .map_err(|_| NodeError::InvalidUrl("failed to rewrite URL scheme".into()))?;

    let path = url.path().trim_end_matches('/').to_string();
    let ws_path = if path.is_empty() {
        "/ws/node".to_string()
    } else if path.ends_with("/ws/node") {
        path
    } else {
        format!("{path}/ws/node")
    };
    url.set_path(&ws_path);
    url.set_query(None);
    url.set_fragment(None);
    Ok(url.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn allows_tls_everywhere_and_plaintext_on_loopback_only() {
        assert!(validate_transport_url("https://paradox.example.com").is_ok());
        assert!(validate_transport_url("wss://paradox.example.com/ws/node").is_ok());
        assert!(validate_transport_url("http://127.0.0.1:8787").is_ok());
        assert!(validate_transport_url("ws://127.0.0.1:8787/ws/node").is_ok());
        assert!(validate_transport_url("http://localhost:8787").is_ok());
        assert!(validate_transport_url("ws://localhost:8787/ws/node").is_ok());
        assert!(validate_transport_url("http://[::1]:8787").is_ok());
        assert!(validate_transport_url("ws://[::1]:8787/ws/node").is_ok());
        assert!(is_insecure_loopback_url("http://127.0.0.1:8787"));
        assert!(!is_insecure_loopback_url("https://127.0.0.1:8787"));
    }

    #[test]
    fn rejects_non_loopback_plaintext_and_bad_schemes() {
        for bad in [
            "http://example.com",
            "ws://example.com/ws/node",
            "http://192.168.1.50:8787",
            "ws://10.0.0.5:8787/ws/node",
            "http://0.0.0.0:8787",
            "http://127.0.0.1.evil.com:8787",
            "http://localhost.evil.com:8787",
            "ftp://127.0.0.1:21",
            "file:///etc/passwd",
            "",
        ] {
            assert!(
                validate_transport_url(bad).is_err(),
                "expected rejection for {bad}"
            );
        }
        assert!(validate_transport_url_with_opts("http://dev.internal:8787", true).is_ok());
    }

    #[test]
    fn converts_http_base_to_ws_node_endpoint() {
        assert_eq!(
            ws_url_from_http("https://paradox.example.com").unwrap(),
            "wss://paradox.example.com/ws/node"
        );
        assert_eq!(
            ws_url_from_http("https://paradox.example.com/sub/").unwrap(),
            "wss://paradox.example.com/sub/ws/node"
        );
        assert_eq!(
            ws_url_from_http("http://127.0.0.1:8787/ws/node?foo=bar").unwrap(),
            "ws://127.0.0.1:8787/ws/node"
        );
        assert_eq!(
            ws_url_from_http("http://[::1]:9000").unwrap(),
            "ws://[::1]:9000/ws/node"
        );
        assert!(ws_url_from_http("http://example.com").is_err());
    }
}
