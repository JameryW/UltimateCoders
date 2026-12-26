//! HTTP signaling surface for the realtime media gateway.
//!
//! Routes:
//! * `POST /realtime/sd` — Skydive-shaped session negotiation (201 Created).
//! * `GET  /realtime/health` — unauthenticated liveness/readiness JSON.
//! * `GET  /realtime/sessions/{id}` — authenticated session snapshot.
//! * `DELETE /realtime/sessions/{id}` — authenticated operator close.
//!
//! When `UC_DASHBOARD_TOKEN` is configured every route except health requires
//! `Authorization: Bearer <token>`. CORS mirrors the gateway's `UC_CORS_MODE`
//! and `UC_CORS_ORIGINS` configuration.

use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::{DefaultBodyLimit, Path, State};
use axum::http::{header, HeaderMap, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{json, Value};
use tokio::net::TcpListener;
use tower_http::cors::{AllowOrigin, Any, CorsLayer};

use crate::core::CloseReason;
use crate::protocol::{SignalRequest, MAX_SIGNAL_BODY_BYTES};
use crate::webrtc::{GatewayError, MediaGateway};

/// HTTP signaling configuration.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct MediaHttpConfig {
    /// Bearer token required by all routes except health. `None` = open access
    /// (development/local fallback; matches the gRPC auth default).
    pub auth_token: Option<String>,
    /// Development CORS: allow any origin.
    pub cors_mode_dev: bool,
    /// Explicit production CORS allowlist (`UC_CORS_ORIGINS`).
    pub cors_origins: Vec<String>,
}

impl MediaHttpConfig {
    pub fn new(auth_token: Option<String>) -> Self {
        Self {
            auth_token: auth_token
                .map(|token| token.trim().to_owned())
                .filter(|token| !token.is_empty()),
            ..Default::default()
        }
    }

    pub fn from_env() -> Self {
        let auth_token = std::env::var("UC_DASHBOARD_TOKEN").ok();
        let cors_mode_dev = std::env::var("UC_CORS_MODE").as_deref() == Ok("dev");
        let cors_origins = std::env::var("UC_CORS_ORIGINS")
            .map(|origins| {
                origins
                    .split(',')
                    .map(str::trim)
                    .filter(|origin| !origin.is_empty())
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default();
        Self {
            auth_token: auth_token
                .map(|token| token.trim().to_owned())
                .filter(|token| !token.is_empty()),
            cors_mode_dev,
            cors_origins,
        }
    }
}

#[derive(Clone)]
struct HttpState {
    gateway: MediaGateway,
    auth_token: Option<Arc<str>>,
}

/// Build the signaling router. Useful for embedding and for in-process tests.
pub fn router(gateway: MediaGateway, config: &MediaHttpConfig) -> Router {
    let state = HttpState {
        gateway,
        auth_token: config
            .auth_token
            .as_deref()
            .map(str::trim)
            .filter(|token| !token.is_empty())
            .map(Arc::<str>::from),
    };
    Router::new()
        .route("/realtime/sd", post(negotiate))
        .route("/realtime/health", get(health))
        .route("/realtime/sessions", get(list_sessions))
        .route(
            "/realtime/sessions/{id}",
            get(session_status).delete(close_session),
        )
        .fallback(not_found)
        .layer(DefaultBodyLimit::max(MAX_SIGNAL_BODY_BYTES))
        .layer(build_cors(config))
        .with_state(state)
}

/// Serve the signaling router on a bound listener until the task is dropped.
pub async fn serve(
    listener: TcpListener,
    gateway: MediaGateway,
    config: MediaHttpConfig,
) -> std::io::Result<()> {
    let app = router(gateway, &config);
    axum::serve(listener, app).await
}

async fn negotiate(State(state): State<HttpState>, headers: HeaderMap, body: Bytes) -> Response {
    if let Some(response) = ensure_authorized(&state, &headers) {
        return response;
    }
    if body.len() > MAX_SIGNAL_BODY_BYTES {
        return error_response(
            StatusCode::PAYLOAD_TOO_LARGE,
            "payload_too_large",
            "session offer exceeds 1048576 bytes",
        );
    }

    let request = match SignalRequest::parse(&body) {
        Ok(request) => request,
        Err(error) => {
            return error_response(
                StatusCode::BAD_REQUEST,
                "invalid_request",
                &error.to_string(),
            );
        }
    };

    match state.gateway.negotiate(request).await {
        Ok(answer) => {
            tracing::info!(session_id = %answer.session_id, "realtime signaling created session");
            (StatusCode::CREATED, Json(answer.to_json())).into_response()
        }
        Err(error) => gateway_error_response(error),
    }
}

async fn health(State(state): State<HttpState>) -> Json<Value> {
    Json(json!({
        "status": "ok",
        "transport": "webrtc",
        "sessions": state.gateway.session_count(),
        "max_sessions": state.gateway.config().max_sessions
    }))
}

async fn session_status(
    State(state): State<HttpState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Response {
    if let Some(response) = ensure_authorized(&state, &headers) {
        return response;
    }
    match state.gateway.session_snapshot(&id) {
        Some(snapshot) => (StatusCode::OK, Json(json!({ "session": snapshot }))).into_response(),
        None => error_response(
            StatusCode::NOT_FOUND,
            "session_not_found",
            "realtime session not found",
        ),
    }
}

async fn list_sessions(State(state): State<HttpState>, headers: HeaderMap) -> Response {
    if let Some(response) = ensure_authorized(&state, &headers) {
        return response;
    }
    (
        StatusCode::OK,
        Json(json!({ "sessions": state.gateway.session_snapshots() })),
    )
        .into_response()
}

async fn close_session(
    State(state): State<HttpState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Response {
    if let Some(response) = ensure_authorized(&state, &headers) {
        return response;
    }
    if state.gateway.close_session(&id, CloseReason::ServerClosed) {
        (
            StatusCode::ACCEPTED,
            Json(json!({ "session": { "id": id, "closing": true } })),
        )
            .into_response()
    } else {
        error_response(
            StatusCode::NOT_FOUND,
            "session_not_found",
            "realtime session not found",
        )
    }
}

async fn not_found() -> Response {
    error_response(
        StatusCode::NOT_FOUND,
        "not_found",
        "realtime media route not found",
    )
}

fn gateway_error_response(error: GatewayError) -> Response {
    match error {
        GatewayError::InvalidRequest(message) => {
            error_response(StatusCode::BAD_REQUEST, "invalid_offer", &message)
        }
        GatewayError::TooManySessions => error_response(
            StatusCode::SERVICE_UNAVAILABLE,
            "too_many_sessions",
            "maximum active realtime sessions reached",
        ),
        GatewayError::Timeout => error_response(
            StatusCode::GATEWAY_TIMEOUT,
            "negotiation_timeout",
            "session negotiation timed out",
        ),
        GatewayError::WebRtc(internal) => {
            tracing::error!(error = %internal, "realtime session negotiation failed");
            error_response(
                StatusCode::INTERNAL_SERVER_ERROR,
                "negotiation_failed",
                "session negotiation failed",
            )
        }
    }
}

fn ensure_authorized(state: &HttpState, headers: &HeaderMap) -> Option<Response> {
    let expected = state.auth_token.as_deref()?;
    let authorized = headers
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.split_once(' '))
        .is_some_and(|(scheme, provided)| {
            scheme.eq_ignore_ascii_case("bearer")
                && constant_time_eq(provided.as_bytes(), expected.as_bytes())
        });
    if authorized {
        return None;
    }
    let mut response = error_response(
        StatusCode::UNAUTHORIZED,
        "unauthorized",
        "missing or invalid bearer token",
    );
    response
        .headers_mut()
        .insert(header::WWW_AUTHENTICATE, HeaderValue::from_static("Bearer"));
    Some(response)
}

fn constant_time_eq(left: &[u8], right: &[u8]) -> bool {
    if left.len() != right.len() {
        return false;
    }
    let mut difference = 0u8;
    for (a, b) in left.iter().zip(right.iter()) {
        difference |= a ^ b;
    }
    difference == 0
}

fn error_response(status: StatusCode, code: &str, message: &str) -> Response {
    (
        status,
        Json(json!({ "error": { "code": code, "message": message } })),
    )
        .into_response()
}

fn build_cors(config: &MediaHttpConfig) -> CorsLayer {
    let methods = [Method::GET, Method::POST, Method::DELETE, Method::OPTIONS];
    let headers = [header::AUTHORIZATION, header::CONTENT_TYPE];
    if config.cors_mode_dev {
        return CorsLayer::new()
            .allow_origin(Any)
            .allow_methods(methods)
            .allow_headers(Any);
    }
    let origins: Vec<HeaderValue> = config
        .cors_origins
        .iter()
        .filter_map(|origin| HeaderValue::from_str(origin).ok())
        .collect();
    if origins.is_empty() {
        CorsLayer::new()
            .allow_methods(methods)
            .allow_headers(headers)
    } else {
        CorsLayer::new()
            .allow_origin(AllowOrigin::list(origins))
            .allow_methods(methods)
            .allow_headers(headers)
    }
}

#[cfg(test)]
mod tests {
    use axum::body::{to_bytes, Body};
    use axum::http::Request;
    use tower::ServiceExt;

    use super::*;
    use crate::protocol::MAX_SIGNAL_BODY_BYTES;
    use crate::webrtc::MediaGatewayConfig;

    const MINIMAL_SDP: &str = "v=0\r\n\
o=- 1 1 IN IP4 127.0.0.1\r\n\
s=-\r\n\
t=0 0\r\n\
m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n\
a=mid:audio\r\n\
m=video 9 UDP/TLS/RTP/SAVPF 106\r\n\
a=mid:video\r\n\
m=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\n\
a=mid:0\r\n";

    fn test_router(config: MediaHttpConfig) -> Router {
        router(
            MediaGateway::with_loopback_agent(MediaGatewayConfig::default()),
            &config,
        )
    }

    fn valid_signal_body() -> String {
        serde_json::json!({
            "session": { "type": "skydive" },
            "transport": { "type": "webrtc", "sdp": MINIMAL_SDP }
        })
        .to_string()
    }

    async fn read_json(response: Response) -> Value {
        let bytes = to_bytes(response.into_body(), 1_048_576).await.unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    #[tokio::test]
    async fn test_http_health_status_and_not_found_routes() {
        let app = test_router(MediaHttpConfig::default());
        let response = app
            .clone()
            .oneshot(
                Request::get("/realtime/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let body = read_json(response).await;
        assert_eq!(body["status"], "ok");
        assert_eq!(body["sessions"], 0);
        assert_eq!(body["transport"], "webrtc");

        let response = app
            .clone()
            .oneshot(
                Request::get("/realtime/sessions/missing")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        assert_eq!(
            read_json(response).await["error"]["code"],
            "session_not_found"
        );

        let response = app
            .clone()
            .oneshot(
                Request::delete("/realtime/sessions/missing")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::NOT_FOUND);

        let response = app
            .oneshot(Request::get("/nope").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        assert_eq!(read_json(response).await["error"]["code"], "not_found");
    }

    #[tokio::test]
    async fn test_http_bearer_auth_protects_signaling_and_sessions_not_health() {
        let app = test_router(MediaHttpConfig::new(Some("s3cret".into())));
        let response = app
            .clone()
            .oneshot(
                Request::post("/realtime/sd")
                    .header(header::CONTENT_TYPE, "application/json")
                    .body(Body::from("{}"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        assert_eq!(
            response.headers().get(header::WWW_AUTHENTICATE).unwrap(),
            "Bearer"
        );
        assert_eq!(read_json(response).await["error"]["code"], "unauthorized");

        let response = app
            .clone()
            .oneshot(
                Request::post("/realtime/sd")
                    .header(header::AUTHORIZATION, "Bearer wrong")
                    .body(Body::from("{}"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

        let response = app
            .clone()
            .oneshot(
                Request::get("/realtime/sessions")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

        let response = app
            .clone()
            .oneshot(
                Request::get("/realtime/sessions")
                    .header(header::AUTHORIZATION, "Bearer s3cret")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        let body = read_json(response).await;
        assert_eq!(body["sessions"], json!([]));

        let response = app
            .clone()
            .oneshot(
                Request::get("/realtime/sessions/missing")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);

        let response = app
            .clone()
            .oneshot(
                Request::post("/realtime/sd")
                    .header(header::AUTHORIZATION, "bearer s3cret")
                    .body(Body::from("{}"))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            read_json(response).await["error"]["code"],
            "invalid_request"
        );

        let response = app
            .oneshot(
                Request::get("/realtime/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
    }

    #[tokio::test]
    async fn test_http_signal_body_limits_validation_and_invalid_offer() {
        let app = test_router(MediaHttpConfig::default());
        let response = app
            .clone()
            .oneshot(
                Request::post("/realtime/sd")
                    .body(Body::from(r#"{"x":1,"x":2}"#))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        assert_eq!(
            read_json(response).await["error"]["code"],
            "invalid_request"
        );

        // Structurally valid signaling body; SDP is rejected by the WebRTC
        // negotiator without creating a session.
        let response = app
            .clone()
            .oneshot(
                Request::post("/realtime/sd")
                    .body(Body::from(valid_signal_body()))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        assert_eq!(read_json(response).await["error"]["code"], "invalid_offer");

        let too_large = vec![b' '; MAX_SIGNAL_BODY_BYTES + 1];
        let response = app
            .oneshot(
                Request::post("/realtime/sd")
                    .body(Body::from(too_large))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::PAYLOAD_TOO_LARGE);
    }

    #[tokio::test]
    async fn test_http_cors_preflight_dev_and_production_allowlist() {
        let app = test_router(MediaHttpConfig {
            cors_mode_dev: false,
            cors_origins: vec!["https://dashboard.example".into()],
            ..Default::default()
        });
        let preflight = |origin: &str| {
            Request::builder()
                .method(Method::OPTIONS)
                .uri("/realtime/sd")
                .header(header::ORIGIN, origin)
                .header(header::ACCESS_CONTROL_REQUEST_METHOD, "POST")
                .header(
                    header::ACCESS_CONTROL_REQUEST_HEADERS,
                    "authorization, content-type",
                )
                .body(Body::empty())
                .unwrap()
        };
        let response = app
            .clone()
            .oneshot(preflight("https://dashboard.example"))
            .await
            .unwrap();
        assert!(response.status().is_success());
        assert_eq!(
            response
                .headers()
                .get(header::ACCESS_CONTROL_ALLOW_ORIGIN)
                .unwrap(),
            "https://dashboard.example"
        );
        assert!(response
            .headers()
            .get(header::ACCESS_CONTROL_ALLOW_HEADERS)
            .unwrap()
            .to_str()
            .unwrap()
            .contains("authorization"));

        let response = app
            .oneshot(preflight("https://evil.example"))
            .await
            .unwrap();
        assert!(response
            .headers()
            .get(header::ACCESS_CONTROL_ALLOW_ORIGIN)
            .is_none());

        let dev_app = test_router(MediaHttpConfig {
            cors_mode_dev: true,
            ..Default::default()
        });
        let response = dev_app
            .oneshot(preflight("https://anything.example"))
            .await
            .unwrap();
        assert_eq!(
            response
                .headers()
                .get(header::ACCESS_CONTROL_ALLOW_ORIGIN)
                .unwrap(),
            "*"
        );
    }
}
