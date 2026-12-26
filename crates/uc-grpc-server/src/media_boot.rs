//! Bootstraps the optional realtime media gateway beside the gRPC gateway.
//!
//! The media listener is additive: a bind failure or invalid media-only
//! configuration logs a warning and leaves the gRPC/control-plane gateway
//! running. `UC_MEDIA_DISABLED=true` turns the subsystem off explicitly.

use std::net::SocketAddr;
use std::sync::Arc;

use tokio::net::TcpListener;
use uc_media::{
    CommandAgent, DecisionAgentConfig, HttpDecisionAgent, IceServerConfig, LoopbackAgent,
    MediaGateway, MediaGatewayConfig, MediaHttpConfig, NoopAgent, DEFAULT_DECISION_ENDPOINT,
};

const DEFAULT_MEDIA_ADDR: &str = "[::]:50052";
const DEFAULT_MAX_SESSIONS: usize = 64;

pub fn media_disabled(value: Option<&str>) -> bool {
    value
        .map(|value| {
            matches!(
                value.trim().to_ascii_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
        .unwrap_or(false)
}

pub fn parse_media_addr(value: Option<&str>) -> Result<SocketAddr, String> {
    let raw = value
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or(DEFAULT_MEDIA_ADDR);
    raw.parse::<SocketAddr>()
        .map_err(|error| format!("invalid media listen address '{raw}': {error}"))
}

pub fn parse_ice_servers(
    urls: Option<&str>,
    username: Option<&str>,
    credential: Option<&str>,
) -> Vec<IceServerConfig> {
    let urls: Vec<String> = urls
        .unwrap_or_default()
        .split([',', ';'])
        .map(str::trim)
        .filter(|url| !url.is_empty())
        .map(str::to_owned)
        .collect();
    if urls.is_empty() {
        return Vec::new();
    }
    vec![IceServerConfig {
        urls,
        username: username.unwrap_or_default().trim().to_owned(),
        credential: credential.unwrap_or_default().trim().to_owned(),
    }]
}

pub fn parse_max_sessions(value: Option<&str>) -> usize {
    value
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .and_then(|value| value.parse::<usize>().ok())
        .filter(|value| *value > 0)
        .unwrap_or(DEFAULT_MAX_SESSIONS)
}

pub fn select_agent(kind: Option<&str>) -> Result<(Arc<dyn CommandAgent>, &'static str), String> {
    match kind.map(str::trim).map(str::to_ascii_lowercase).as_deref() {
        Some("noop" | "silent" | "none") => Ok((Arc::new(NoopAgent), "noop")),
        Some("decision" | "valen" | "model") => {
            let config = DecisionAgentConfig::from_env();
            let agent = HttpDecisionAgent::new(config)
                .map_err(|error| format!("invalid decision agent configuration: {error}"))?;
            Ok((Arc::new(agent), "decision"))
        }
        _ => Ok((Arc::new(LoopbackAgent::new()), "loopback")),
    }
}

/// Bind and spawn the realtime media HTTP/WebRTC listener. Returns the gateway
/// handle when the listener started; `None` when disabled or degraded.
pub async fn spawn_media_gateway() -> Option<MediaGateway> {
    if media_disabled(std::env::var("UC_MEDIA_DISABLED").ok().as_deref()) {
        tracing::info!("Realtime media gateway disabled by UC_MEDIA_DISABLED");
        return None;
    }

    let addr = match parse_media_addr(std::env::var("UC_MEDIA_ADDR").ok().as_deref()) {
        Ok(addr) => addr,
        Err(error) => {
            tracing::warn!(%error, "Realtime media gateway disabled: invalid UC_MEDIA_ADDR");
            return None;
        }
    };
    let listener = match TcpListener::bind(addr).await {
        Ok(listener) => listener,
        Err(error) => {
            tracing::warn!(
                %addr,
                %error,
                "Realtime media listener bind failed; gRPC gateway continues without media"
            );
            return None;
        }
    };
    let actual_addr = listener.local_addr().unwrap_or(addr);

    let max_sessions = parse_max_sessions(std::env::var("UC_MEDIA_MAX_SESSIONS").ok().as_deref());
    let ice_servers = parse_ice_servers(
        std::env::var("UC_MEDIA_ICE_SERVERS").ok().as_deref(),
        std::env::var("UC_MEDIA_ICE_USERNAME").ok().as_deref(),
        std::env::var("UC_MEDIA_ICE_CREDENTIAL").ok().as_deref(),
    );
    let config = MediaGatewayConfig {
        ice_servers,
        max_sessions,
        ..Default::default()
    };
    let (agent, agent_name) = match select_agent(std::env::var("UC_MEDIA_AGENT").ok().as_deref()) {
        Ok(selected) => selected,
        Err(error) => {
            tracing::warn!(%error, "Realtime media gateway disabled: invalid agent configuration");
            return None;
        }
    };
    let gateway = MediaGateway::new(config.clone(), agent);
    let http_config = MediaHttpConfig::from_env();
    let auth_enabled = http_config.auth_token.is_some();

    if config
        .ice_servers
        .iter()
        .flat_map(|server| server.urls.iter())
        .any(|url| url.starts_with("turn:") || url.starts_with("turns:"))
        && config
            .ice_servers
            .iter()
            .any(|server| server.username.is_empty() || server.credential.is_empty())
    {
        tracing::warn!(
            "TURN server configured without UC_MEDIA_ICE_USERNAME/UC_MEDIA_ICE_CREDENTIAL; TURN allocations may fail"
        );
    }

    let server_gateway = gateway.clone();
    tokio::spawn(async move {
        if let Err(error) = uc_media::http::serve(listener, server_gateway, http_config).await {
            tracing::error!(%error, "Realtime media HTTP server stopped");
        }
    });
    tracing::info!(
        %actual_addr,
        auth_enabled,
        agent = agent_name,
        max_sessions = config.max_sessions,
        ice_servers = config.ice_servers.len(),
        "Realtime media gateway listening (POST /realtime/sd)"
    );
    if agent_name == "decision" {
        let endpoint = std::env::var("UC_MEDIA_DECISION_URL")
            .unwrap_or_else(|_| DEFAULT_DECISION_ENDPOINT.to_owned());
        tracing::info!(%endpoint, "Realtime media decision agent enabled");
    }
    if !auth_enabled {
        tracing::info!(
            "Realtime media auth disabled (UC_DASHBOARD_TOKEN unset — open access, dev/local mode)"
        );
    }
    Some(gateway)
}

#[cfg(test)]
mod tests {
    use std::net::{Ipv4Addr, Ipv6Addr, SocketAddrV4, SocketAddrV6};

    use super::*;

    #[test]
    fn test_media_disabled_flag_parsing() {
        for value in ["1", "true", "TRUE", " yes ", "On"] {
            assert!(
                media_disabled(Some(value)),
                "expected disabled for {value:?}"
            );
        }
        for value in [
            None,
            Some(""),
            Some("0"),
            Some("false"),
            Some("off"),
            Some("no"),
        ] {
            assert!(!media_disabled(value), "expected enabled for {value:?}");
        }
    }

    #[test]
    fn test_parse_media_addr_default_and_override() {
        assert_eq!(
            parse_media_addr(None).unwrap(),
            SocketAddr::V6(SocketAddrV6::new(Ipv6Addr::UNSPECIFIED, 50_052, 0, 0))
        );
        assert_eq!(
            parse_media_addr(Some(" 127.0.0.1:6000 ")).unwrap(),
            SocketAddr::V4(SocketAddrV4::new(Ipv4Addr::LOCALHOST, 6000))
        );
        assert!(parse_media_addr(Some("")).is_ok());
        assert!(parse_media_addr(Some("not-an-address")).is_err());
        assert!(parse_media_addr(Some("localhost:50052")).is_err());
    }

    #[test]
    fn test_parse_ice_servers_optional_credentials() {
        assert!(parse_ice_servers(None, None, None).is_empty());
        assert!(parse_ice_servers(Some("  "), Some("user"), Some("pass")).is_empty());
        let servers = parse_ice_servers(
            Some("stun:stun.example:3478, turn:turn.example:3478;stun:other.example"),
            Some(" user "),
            Some(" pass "),
        );
        assert_eq!(servers.len(), 1);
        assert_eq!(
            servers[0].urls,
            vec![
                "stun:stun.example:3478",
                "turn:turn.example:3478",
                "stun:other.example"
            ]
        );
        assert_eq!(servers[0].username, "user");
        assert_eq!(servers[0].credential, "pass");
    }

    #[test]
    fn test_parse_max_sessions_and_agent_selection() {
        assert_eq!(parse_max_sessions(None), DEFAULT_MAX_SESSIONS);
        assert_eq!(parse_max_sessions(Some("12")), 12);
        assert_eq!(parse_max_sessions(Some("0")), DEFAULT_MAX_SESSIONS);
        assert_eq!(parse_max_sessions(Some("-1")), DEFAULT_MAX_SESSIONS);
        assert_eq!(parse_max_sessions(Some("abc")), DEFAULT_MAX_SESSIONS);
        assert_eq!(select_agent(None).unwrap().1, "loopback");
        assert_eq!(select_agent(Some(" LOOPBACK ")).unwrap().1, "loopback");
        assert_eq!(select_agent(Some("noop")).unwrap().1, "noop");
        assert_eq!(select_agent(Some("silent")).unwrap().1, "noop");
        assert_eq!(select_agent(Some("decision")).unwrap().1, "decision");
        assert_eq!(select_agent(Some(" VALEN ")).unwrap().1, "decision");
        assert_eq!(select_agent(Some("unknown")).unwrap().1, "loopback");
    }
}
