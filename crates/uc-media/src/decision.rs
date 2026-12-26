//! HTTP bridge to the local Valen decision model service.
//!
//! The gateway forwards the latest typed instruction, the current STIME frame
//! reference and a decodable H.264 GOP to the Python decision service. The
//! service runs Valen-CUA-Preview and returns high-level computer commands.
//! This module validates and narrows those commands to a safe allowlist
//! (`computer.move`, `computer.click`, `computer.label`), wraps them in
//! frame-linked command updates, and exposes them asynchronously through
//! [`CommandAgent::poll`] so model latency never blocks the WebRTC media path.

use std::collections::{HashMap, VecDeque};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use base64::Engine as _;
use reqwest::Client;
use serde::Deserialize;
use serde_json::{json, Value};
use thiserror::Error;

use crate::agent::{
    AgentDirective, CommandAgent, FrameContext, InstructionContext, ResultContext,
    VideoFrameContext,
};
use crate::frame_timing::h264_annexb_nal_units;
use crate::protocol::{utf16_len, CommandUpdate, MAX_INSTRUCTION_UTF16};

pub const DEFAULT_DECISION_ENDPOINT: &str = "http://127.0.0.1:8088/v1/decide";
pub const DEFAULT_DECISION_TIMEOUT: Duration = Duration::from_secs(20);
pub const DEFAULT_DECISION_MAX_GOP_BYTES: usize = 8 * 1024 * 1024;

const MAX_DECISION_RESPONSE_BYTES: usize = 256 * 1024;
const MAX_DECISION_COMMANDS: usize = 8;
const MAX_DECISION_QUEUE: usize = 512;
const MAX_AGENT_SESSIONS: usize = 512;
const MAX_PARAMETER_SET_BYTES: usize = 64 * 1024;
const MAX_ABSOLUTE_COORDINATE: i64 = 1_000_000;
const MAX_RELATIVE_COORDINATE: i64 = 1_000_000;

#[derive(Debug, Error)]
pub enum DecisionAgentError {
    #[error("invalid decision service endpoint: {0}")]
    InvalidEndpoint(String),
    #[error("failed to build decision HTTP client: {0}")]
    Client(String),
}

/// Configuration for [`HttpDecisionAgent`].
#[derive(Debug, Clone)]
pub struct DecisionAgentConfig {
    /// Full URL of the Python service's `POST /v1/decide` endpoint.
    pub endpoint: String,
    /// End-to-end HTTP timeout. Model inference happens serially in the local
    /// service, so this includes any queueing behind another session.
    pub request_timeout: Duration,
    /// Maximum Annex-B GOP payload forwarded to the model service.
    pub max_gop_bytes: usize,
}

impl Default for DecisionAgentConfig {
    fn default() -> Self {
        Self {
            endpoint: DEFAULT_DECISION_ENDPOINT.to_owned(),
            request_timeout: DEFAULT_DECISION_TIMEOUT,
            max_gop_bytes: DEFAULT_DECISION_MAX_GOP_BYTES,
        }
    }
}

impl DecisionAgentConfig {
    /// Read `UC_MEDIA_DECISION_URL`, `UC_MEDIA_DECISION_TIMEOUT_MS` and
    /// `UC_MEDIA_DECISION_MAX_GOP_BYTES`, falling back to the defaults.
    pub fn from_env() -> Self {
        let mut config = Self::default();
        if let Ok(endpoint) = std::env::var("UC_MEDIA_DECISION_URL") {
            if !endpoint.trim().is_empty() {
                config.endpoint = endpoint.trim().to_owned();
            }
        }
        if let Ok(raw) = std::env::var("UC_MEDIA_DECISION_TIMEOUT_MS") {
            if let Ok(milliseconds) = raw.trim().parse::<u64>() {
                if milliseconds >= 100 {
                    config.request_timeout = Duration::from_millis(milliseconds);
                }
            }
        }
        if let Ok(raw) = std::env::var("UC_MEDIA_DECISION_MAX_GOP_BYTES") {
            if let Ok(bytes) = raw.trim().parse::<usize>() {
                if bytes >= 1024 {
                    config.max_gop_bytes = bytes;
                }
            }
        }
        config
    }
}

/// Asynchronous agent backed by the local Valen decision HTTP service.
///
/// For each accepted instruction the next eligible post-instruction access
/// unit triggers at most one model request. Only a decodable GOP (starting at
/// an IDR and carrying cached SPS/PPS parameter sets) is sent. Responses are
/// discarded if a newer instruction superseded them.
pub struct HttpDecisionAgent {
    config: DecisionAgentConfig,
    client: Client,
    state: Arc<Mutex<AgentState>>,
    ready: Arc<Mutex<VecDeque<QueuedDirective>>>,
}

struct QueuedDirective {
    session_id: String,
    directive: AgentDirective,
}

#[derive(Default)]
struct AgentState {
    sessions: HashMap<String, SessionState>,
    next_request_id: u64,
}

#[derive(Default)]
struct SessionState {
    instruction: Option<PendingInstruction>,
    gop: GopBuffer,
}

struct PendingInstruction {
    version: u64,
    generation: u64,
    text: String,
    requested: bool,
}

struct PendingDecisionRequest {
    request_id: u64,
    session_id: String,
    instruction_version: u64,
    frame_generation: u64,
    capture_ms: u64,
    instruction: String,
    gop: Vec<u8>,
}

#[derive(Default)]
struct GopBuffer {
    prefix: Vec<u8>,
    gop: Vec<u8>,
    has_idr: bool,
}

impl GopBuffer {
    /// Add one Annex-B access unit. Returns whether the buffer now holds a
    /// decodable GOP (parameter sets plus IDR and any subsequent P frames).
    fn push(&mut self, annexb: &[u8], max_bytes: usize) -> bool {
        let nals = h264_annexb_nal_units(annexb);
        if nals.is_empty() || max_bytes == 0 {
            return false;
        }
        let mut is_idr = false;
        let mut au_has_sps = false;
        let mut au_has_pps = false;
        for nal in &nals {
            let Some(&header) = nal.first() else {
                continue;
            };
            match header & 0x1f {
                5 => is_idr = true,
                7 => {
                    au_has_sps = true;
                    self.remember_parameter_set(nal);
                }
                8 => {
                    au_has_pps = true;
                    self.remember_parameter_set(nal);
                }
                _ => {}
            }
        }

        if is_idr {
            self.gop.clear();
            if !(au_has_sps && au_has_pps) {
                self.gop.extend_from_slice(&self.prefix);
            }
            self.gop.extend_from_slice(annexb);
            self.has_idr = true;
        } else if self.has_idr {
            if self.gop.len().saturating_add(annexb.len()) > max_bytes {
                self.invalidate();
            } else {
                self.gop.extend_from_slice(annexb);
            }
        }

        if self.gop.len() > max_bytes {
            self.invalidate();
        }
        self.has_idr && !self.gop.is_empty()
    }

    fn remember_parameter_set(&mut self, nal: &[u8]) {
        if self.prefix.len().saturating_add(4 + nal.len()) > MAX_PARAMETER_SET_BYTES {
            return;
        }
        if self.prefix.windows(nal.len()).any(|window| window == nal) {
            return;
        }
        self.prefix.extend_from_slice(&[0, 0, 0, 1]);
        self.prefix.extend_from_slice(nal);
    }

    fn invalidate(&mut self) {
        self.gop.clear();
        self.has_idr = false;
    }

    fn payload(&self) -> Option<&[u8]> {
        (self.has_idr && !self.gop.is_empty()).then_some(self.gop.as_slice())
    }
}

impl HttpDecisionAgent {
    pub fn new(config: DecisionAgentConfig) -> Result<Self, DecisionAgentError> {
        let url = reqwest::Url::parse(&config.endpoint)
            .map_err(|error| DecisionAgentError::InvalidEndpoint(format!("{error}")))?;
        if !matches!(url.scheme(), "http" | "https") {
            return Err(DecisionAgentError::InvalidEndpoint(
                "endpoint must use http or https".to_owned(),
            ));
        }
        let client = Client::builder()
            .timeout(config.request_timeout)
            .build()
            .map_err(|error| DecisionAgentError::Client(error.to_string()))?;
        Ok(Self {
            config,
            client,
            state: Arc::new(Mutex::new(AgentState::default())),
            ready: Arc::new(Mutex::new(VecDeque::new())),
        })
    }

    pub fn config(&self) -> &DecisionAgentConfig {
        &self.config
    }

    fn spawn_request(&self, request: PendingDecisionRequest) {
        let PendingDecisionRequest {
            request_id,
            session_id,
            instruction_version,
            frame_generation,
            capture_ms,
            instruction,
            gop,
        } = request;
        let Ok(handle) = tokio::runtime::Handle::try_current() else {
            tracing::warn!("decision agent requires a Tokio runtime");
            return;
        };
        let client = self.client.clone();
        let endpoint = self.config.endpoint.clone();
        let state = Arc::clone(&self.state);
        let ready = Arc::clone(&self.ready);
        handle.spawn(async move {
            let started = Instant::now();
            let payload = json!({
                "session_id": session_id,
                "instruction": instruction,
                "frame": {
                    "capture_ms": capture_ms,
                    "generation": frame_generation,
                    "instruction_version": instruction_version,
                    "h264_annexb_base64": base64::engine::general_purpose::STANDARD.encode(&gop),
                }
            });
            let reply = match request_decision(&client, &endpoint, &payload).await {
                Ok(reply) => reply,
                Err(error) => {
                    tracing::warn!(session_id = %session_id, error = %error, "decision model request failed");
                    return;
                }
            };
            if let Some(error) = &reply.error {
                tracing::warn!(session_id = %session_id, error = %error, "decision model reported an error");
                return;
            }
            let commands = sanitize_commands(&reply.commands);
            if commands.is_empty() {
                tracing::info!(
                    session_id = %session_id,
                    model = reply.model.as_deref().unwrap_or("valen"),
                    action = reply.action.as_deref().unwrap_or("none"),
                    intent = reply.intent.as_deref().unwrap_or("unknown"),
                    "decision model returned no safe commands"
                );
                return;
            }

            let still_current = {
                let state = state
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                state
                    .sessions
                    .get(&session_id)
                    .and_then(|session| session.instruction.as_ref())
                    .is_some_and(|instruction| {
                        instruction.version == instruction_version && instruction.requested
                    })
            };
            if !still_current {
                tracing::debug!(session_id = %session_id, "discarding stale decision response");
                return;
            }

            let directive = AgentDirective::CommandUpdates(build_command_updates(
                request_id,
                capture_ms,
                commands,
            ));
            {
                let mut queue = ready
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner());
                if queue.len() >= MAX_DECISION_QUEUE {
                    queue.pop_front();
                    tracing::warn!("decision directive queue full; dropped oldest entry");
                }
                queue.push_back(QueuedDirective {
                    session_id: session_id.clone(),
                    directive,
                });
            }
            tracing::info!(
                session_id = %session_id,
                model = reply.model.as_deref().unwrap_or("valen"),
                action = reply.action.as_deref().unwrap_or("unknown"),
                intent = reply.intent.as_deref().unwrap_or("unknown"),
                confidence = reply.confidence.unwrap_or(0.0),
                model_latency_ms = reply.latency_ms.unwrap_or(0.0),
                round_trip_ms = started.elapsed().as_millis() as u64,
                command_updates = 2,
                "decision model commands queued"
            );
        });
    }
}

impl CommandAgent for HttpDecisionAgent {
    fn on_instruction(&self, context: &InstructionContext) -> Vec<AgentDirective> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if !state.sessions.contains_key(&context.session_id)
            && state.sessions.len() >= MAX_AGENT_SESSIONS
        {
            if let Some(oldest) = state.sessions.keys().next().cloned() {
                state.sessions.remove(&oldest);
            }
        }
        let session = state
            .sessions
            .entry(context.session_id.clone())
            .or_default();
        session.instruction = Some(PendingInstruction {
            version: context.instruction_version,
            generation: context.frame_generation,
            text: context.text.clone(),
            requested: false,
        });
        Vec::new()
    }

    fn on_frame(&self, _context: &FrameContext) -> Vec<AgentDirective> {
        Vec::new()
    }

    fn on_video_frame(&self, context: &VideoFrameContext) -> Vec<AgentDirective> {
        let max_gop_bytes = self.config.max_gop_bytes;
        let prepared = {
            let mut state = self
                .state
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let request_id = state.next_request_id;
            let (version, instruction, gop) = {
                let session = state
                    .sessions
                    .entry(context.session_id.clone())
                    .or_default();
                let decodable = session.gop.push(&context.h264_annexb, max_gop_bytes);
                if !decodable {
                    return Vec::new();
                }
                let Some(instruction) = session.instruction.as_mut() else {
                    return Vec::new();
                };
                if instruction.version != context.instruction_version
                    || instruction.generation != context.frame.generation
                    || instruction.requested
                {
                    return Vec::new();
                }
                let Some(gop) = session.gop.payload().map(<[u8]>::to_vec) else {
                    return Vec::new();
                };
                instruction.requested = true;
                (instruction.version, instruction.text.clone(), gop)
            };
            state.next_request_id = request_id.wrapping_add(1);
            (request_id, version, instruction, gop)
        };
        let (request_id, version, instruction, gop) = prepared;
        self.spawn_request(PendingDecisionRequest {
            request_id,
            session_id: context.session_id.clone(),
            instruction_version: version,
            frame_generation: context.frame.generation,
            capture_ms: context.frame.capture_ms,
            instruction,
            gop,
        });
        Vec::new()
    }

    fn on_result(&self, _context: &ResultContext) -> Vec<AgentDirective> {
        Vec::new()
    }

    fn poll(&self, session_id: &str) -> Vec<AgentDirective> {
        let mut queue = self
            .ready
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut drained = Vec::new();
        let mut keep = VecDeque::with_capacity(queue.len());
        while let Some(entry) = queue.pop_front() {
            if entry.session_id == session_id {
                drained.push(entry.directive);
            } else {
                keep.push_back(entry);
            }
        }
        *queue = keep;
        drained
    }

    fn forget_session(&self, session_id: &str) {
        self.state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .sessions
            .remove(session_id);
        self.ready
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .retain(|entry| entry.session_id != session_id);
    }
}

#[derive(Debug, Deserialize)]
struct DecisionReply {
    #[serde(default)]
    commands: Vec<Value>,
    #[serde(default)]
    action: Option<String>,
    #[serde(default)]
    intent: Option<String>,
    #[serde(default)]
    confidence: Option<f64>,
    #[serde(default)]
    latency_ms: Option<f64>,
    #[serde(default)]
    model: Option<String>,
    #[serde(default)]
    error: Option<String>,
}

async fn request_decision(
    client: &Client,
    endpoint: &str,
    payload: &Value,
) -> Result<DecisionReply, String> {
    let response = client
        .post(endpoint)
        .json(payload)
        .send()
        .await
        .map_err(|error| format!("request failed: {error}"))?;
    let status = response.status();
    let body = response
        .bytes()
        .await
        .map_err(|error| format!("failed to read response: {error}"))?;
    if !status.is_success() {
        return Err(format!("decision service returned HTTP {status}"));
    }
    if body.len() > MAX_DECISION_RESPONSE_BYTES {
        return Err("decision service response is too large".to_owned());
    }
    serde_json::from_slice(&body).map_err(|error| format!("invalid response JSON: {error}"))
}

fn build_command_updates(
    request_id: u64,
    capture_ms: u64,
    commands: Vec<Value>,
) -> Vec<CommandUpdate> {
    let mut updates = Vec::with_capacity(commands.len() * 2);
    for (index, command) in commands.into_iter().enumerate() {
        let kind = command
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("computer.label")
            .to_owned();
        let command_id = format!("decision-{request_id}-{index}");
        updates.push(CommandUpdate::begin(
            command_id.clone(),
            Some(kind.clone()),
            Some(capture_ms),
        ));
        updates.push(CommandUpdate::ready(
            command_id,
            kind,
            command,
            Some(capture_ms),
        ));
    }
    updates
}

fn sanitize_commands(commands: &[Value]) -> Vec<Value> {
    commands
        .iter()
        .take(MAX_DECISION_COMMANDS)
        .filter_map(normalize_command)
        .collect()
}

fn normalize_command(value: &Value) -> Option<Value> {
    let object = value.as_object()?;
    match object.get("type")?.as_str()? {
        "computer.move" => {
            let x = normalize_axis(object.get("x")?)?;
            let y = normalize_axis(object.get("y")?)?;
            Some(json!({ "type": "computer.move", "x": x, "y": y }))
        }
        "computer.click" => {
            let button = match object.get("button")?.as_str()? {
                "left" => "left",
                "right" => "right",
                _ => return None,
            };
            Some(json!({ "type": "computer.click", "button": button }))
        }
        "computer.label" => {
            let text = object.get("text")?.as_str()?;
            if text.trim().is_empty() || utf16_len(text) > MAX_INSTRUCTION_UTF16 {
                return None;
            }
            Some(json!({ "type": "computer.label", "text": text }))
        }
        _ => None,
    }
}

fn normalize_axis(value: &Value) -> Option<Value> {
    let object = value.as_object()?;
    match (object.get("absolute"), object.get("relative")) {
        (Some(absolute), None) => {
            let value = absolute.as_i64()?;
            if !(0..=MAX_ABSOLUTE_COORDINATE).contains(&value) {
                return None;
            }
            Some(json!({ "absolute": value }))
        }
        (None, Some(relative)) => {
            let value = relative.as_i64()?;
            if !(-MAX_RELATIVE_COORDINATE..=MAX_RELATIVE_COORDINATE).contains(&value) {
                return None;
            }
            Some(json!({ "relative": value }))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;
    use std::time::Duration;

    use axum::extract::State;
    use axum::routing::post;
    use axum::{Json, Router};
    use serde_json::{json, Value};
    use tokio::net::TcpListener;
    use tokio::sync::Mutex as AsyncMutex;

    use super::*;
    use crate::agent::CommandAgent;
    use crate::core::{SessionCore, SessionPhase};
    use crate::frame_timing::{h264_annexb_nal_types, FrameIndex, FrameTiming};

    fn raw_nal(nal_type: u8, payload: &[u8]) -> Vec<u8> {
        let mut nal = vec![0x60 | (nal_type & 0x1f)];
        nal.extend_from_slice(payload);
        nal
    }

    fn annexb(nal_type: u8, payload: &[u8]) -> Vec<u8> {
        let mut bytes = vec![0, 0, 0, 1];
        bytes.extend_from_slice(&raw_nal(nal_type, payload));
        bytes
    }

    fn idr_au() -> Vec<u8> {
        let mut au = Vec::new();
        au.extend_from_slice(&annexb(7, &[0x42, 0x00, 0x1f]));
        au.extend_from_slice(&annexb(8, &[0xce, 0x3c, 0x80]));
        au.extend_from_slice(&annexb(5, &[0xaa, 0xbb, 0xcc]));
        au
    }

    fn delta_au() -> Vec<u8> {
        annexb(1, &[0x11, 0x22, 0x33])
    }

    #[test]
    fn test_gop_buffer_waits_for_idr_prefixes_parameter_sets_and_resets() {
        let mut buffer = GopBuffer::default();
        assert!(!buffer.push(&delta_au(), 1024));
        assert!(buffer.payload().is_none());

        let first = idr_au();
        assert!(buffer.push(&first, 1024));
        assert_eq!(buffer.payload(), Some(first.as_slice()));

        let delta = delta_au();
        assert!(buffer.push(&delta, 1024));
        let payload = buffer.payload().unwrap().to_vec();
        assert!(payload.ends_with(&delta));
        assert_eq!(h264_annexb_nal_types(&payload), vec![7, 8, 5, 1]);

        // A later IDR without in-band SPS/PPS receives the remembered prefix.
        let bare_idr = annexb(13, &[1]) // placeholder to make sure non-IDR doesn't reset
            .into_iter()
            .chain(annexb(5, &[0x99, 0x88]))
            .collect::<Vec<_>>();
        // The first NAL is type 13, the second is IDR (type 5).
        assert!(buffer.push(&bare_idr, 1024));
        let payload = buffer.payload().unwrap();
        let types = h264_annexb_nal_types(payload);
        assert!(types.starts_with(&[7, 8, 13, 5]));
        assert!(!payload.ends_with(&delta));

        // Overflow invalidates the GOP until a new IDR arrives.
        assert!(!buffer.push(&delta_au(), 8));
        assert!(buffer.payload().is_none());
        assert!(buffer.push(&idr_au(), 1024));
    }

    #[test]
    fn test_decision_commands_are_narrowed_to_safe_allowlist() {
        let commands = vec![
            json!({"type":"computer.move","x":{"absolute":120},"y":{"relative":-3},"junk":true}),
            json!({"type":"computer.click","button":"left"}),
            json!({"type":"computer.hangup"}),
            json!({"type":"computer.click","button":"middle"}),
            json!({"type":"computer.move","x":{"absolute":-1},"y":{"absolute":2}}),
            json!({"type":"computer.label","text":"   "}),
            json!({"type":"computer.label","text":"fallback label"}),
        ];
        let sanitized = sanitize_commands(&commands);
        assert_eq!(sanitized.len(), 3);
        assert_eq!(
            sanitized[0],
            json!({"type":"computer.move","x":{"absolute":120},"y":{"relative":-3}})
        );
        assert_eq!(
            sanitized[1],
            json!({"type":"computer.click","button":"left"})
        );
        assert_eq!(
            sanitized[2],
            json!({"type":"computer.label","text":"fallback label"})
        );
    }

    #[derive(Clone)]
    struct MockDecisionState {
        requests: Arc<AsyncMutex<Vec<Value>>>,
        reply: Arc<AsyncMutex<Value>>,
        delay_ms: Arc<AtomicUsize>,
    }

    async fn mock_decide(
        State(state): State<MockDecisionState>,
        Json(body): Json<Value>,
    ) -> Json<Value> {
        state.requests.lock().await.push(body);
        let delay = state.delay_ms.load(Ordering::SeqCst) as u64;
        if delay > 0 {
            tokio::time::sleep(Duration::from_millis(delay)).await;
        }
        Json(state.reply.lock().await.clone())
    }

    async fn start_mock(reply: Value) -> (String, MockDecisionState) {
        let state = MockDecisionState {
            requests: Arc::new(AsyncMutex::new(Vec::new())),
            reply: Arc::new(AsyncMutex::new(reply)),
            delay_ms: Arc::new(AtomicUsize::new(0)),
        };
        let app = Router::new()
            .route("/v1/decide", post(mock_decide))
            .with_state(state.clone());
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });
        (format!("http://{address}/v1/decide"), state)
    }

    async fn wait_for<T>(mut check: impl FnMut() -> Option<T>) -> T {
        tokio::time::timeout(Duration::from_secs(4), async {
            loop {
                if let Some(value) = check() {
                    return value;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("timed out waiting for asynchronous decision")
    }

    async fn wait_requests(state: &MockDecisionState, count: usize) -> Vec<Value> {
        tokio::time::timeout(Duration::from_secs(4), async {
            loop {
                let requests = state.requests.lock().await;
                if requests.len() >= count {
                    return requests.clone();
                }
                drop(requests);
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("timed out waiting for decision requests")
    }

    fn instruction_event(text: &str, event_id: &str) -> Vec<u8> {
        json!({
            "type": "input.text.append",
            "event_id": event_id,
            "submission_id": format!("sub-{event_id}"),
            "source": "typed",
            "text": text
        })
        .to_string()
        .into_bytes()
    }

    fn result_event(command_ids: &[&str], event_id: &str) -> Vec<u8> {
        let results: Vec<Value> = command_ids
            .iter()
            .map(|command_id| json!({"command_id": command_id, "status": "succeeded"}))
            .collect();
        json!({
            "type": "computer.command.results",
            "event_id": event_id,
            "held_modifiers": [],
            "results": results
        })
        .to_string()
        .into_bytes()
    }

    #[tokio::test]
    async fn test_http_decision_agent_end_to_end_with_core_and_mock_service() {
        let reply = json!({
            "action": "click",
            "intent": "new_instruction",
            "confidence": 0.93,
            "latency_ms": 12.5,
            "model": "valen-cua-preview-v2",
            "commands": [
                {"type": "computer.move", "x": {"absolute": 400}, "y": {"absolute": 300}},
                {"type": "computer.click", "button": "left"}
            ]
        });
        let (endpoint, mock) = start_mock(reply).await;
        let agent = HttpDecisionAgent::new(DecisionAgentConfig {
            endpoint,
            request_timeout: Duration::from_secs(2),
            max_gop_bytes: 1024 * 1024,
        })
        .unwrap();
        let frames = FrameIndex::new();
        let mut core = SessionCore::new("decision-session");
        let open = core.on_channel_open();
        assert_eq!(open.outbound.len(), 1);

        let ack = core.on_client_message(
            &instruction_event("Click on Appearance", "e1"),
            false,
            &frames,
            &agent,
        );
        assert_eq!(ack.outbound.len(), 1);
        assert!(core.snapshot().close_reason.is_none());
        assert_eq!(core.phase(), SessionPhase::Active);

        let au = idr_au();
        let initial = core.on_video_access_unit(
            FrameTiming {
                capture_ms: 500,
                elapsed_us: 10,
            },
            Arc::from(au.clone()),
            &frames,
            &agent,
        );
        assert!(
            initial.outbound.is_empty(),
            "HTTP model latency must be asynchronous"
        );

        let requests = wait_requests(&mock, 1).await;
        let request = &requests[0];
        assert_eq!(request["session_id"], "decision-session");
        assert_eq!(request["instruction"], "Click on Appearance");
        assert_eq!(request["frame"]["capture_ms"], 500);
        let encoded = request["frame"]["h264_annexb_base64"]
            .as_str()
            .expect("frame payload");
        let decoded = base64::engine::general_purpose::STANDARD
            .decode(encoded)
            .unwrap();
        assert_eq!(decoded, au);

        let directives = wait_for(|| {
            let mut drained = agent.poll("decision-session");
            (!drained.is_empty()).then(|| std::mem::take(&mut drained))
        })
        .await;
        assert_eq!(directives.len(), 1);
        let actions = core.apply_agent_directives(directives);
        assert_eq!(actions.outbound.len(), 1);
        let event: Value = serde_json::from_str(&actions.outbound[0]).unwrap();
        assert_eq!(event["type"], "computer.commands");
        assert_eq!(event["batch_seq"], 0);
        let updates = event["updates"].as_array().unwrap();
        assert_eq!(updates.len(), 4);
        assert_eq!(updates[0]["op"], "begin");
        assert_eq!(updates[0]["command_id"], "decision-0-0");
        assert_eq!(updates[0]["input_video_capture_ntp_ms"], 500);
        assert_eq!(updates[1]["op"], "ready");
        assert_eq!(updates[1]["command"]["type"], "computer.move");
        assert_eq!(updates[1]["command"]["x"]["absolute"], 400);
        assert_eq!(updates[3]["command"]["type"], "computer.click");
        assert_eq!(updates[3]["command"]["button"], "left");
        assert_eq!(core.snapshot().pending_results, 2);
        assert_eq!(core.snapshot().stats.commands_issued, 2);

        // Results are consumed normally and the instruction yields no extra
        // model requests without a new instruction.
        let results = core.on_client_message(
            &result_event(&["decision-0-0", "decision-0-1"], "e2"),
            false,
            &frames,
            &agent,
        );
        assert!(results.outbound.is_empty());
        assert_eq!(core.snapshot().pending_results, 0);
        let extra = core.on_video_access_unit(
            FrameTiming {
                capture_ms: 550,
                elapsed_us: 20,
            },
            Arc::from(delta_au()),
            &frames,
            &agent,
        );
        assert!(extra.outbound.is_empty());
        tokio::time::sleep(Duration::from_millis(60)).await;
        assert_eq!(mock.requests.lock().await.len(), 1);

        // A second instruction uses the next post-instruction frame and keeps
        // the previous GOP parameter sets as a prefix when the new IDR omits them.
        *mock.reply.lock().await = json!({
            "action": "label",
            "intent": "background",
            "confidence": 0.8,
            "commands": [
                {"type": "computer.label", "text": "Decision: background (80%)"},
                {"type": "computer.hangup"}
            ]
        });
        let ack = core.on_client_message(
            &instruction_event("background chatter", "e3"),
            false,
            &frames,
            &agent,
        );
        assert_eq!(ack.outbound.len(), 1);
        let later_idr = annexb(5, &[0x77, 0x66]);
        core.on_video_access_unit(
            FrameTiming {
                capture_ms: 600,
                elapsed_us: 30,
            },
            Arc::from(later_idr.clone()),
            &frames,
            &agent,
        );
        let requests = wait_requests(&mock, 2).await;
        let second = &requests[1];
        assert_eq!(second["instruction"], "background chatter");
        assert_eq!(second["frame"]["capture_ms"], 600);
        let decoded = base64::engine::general_purpose::STANDARD
            .decode(second["frame"]["h264_annexb_base64"].as_str().unwrap())
            .unwrap();
        assert!(decoded.ends_with(&later_idr));
        assert_eq!(h264_annexb_nal_types(&decoded), vec![7, 8, 5]);

        let directives = wait_for(|| {
            let mut drained = agent.poll("decision-session");
            (!drained.is_empty()).then(|| std::mem::take(&mut drained))
        })
        .await;
        let actions = core.apply_agent_directives(directives);
        let event: Value = serde_json::from_str(&actions.outbound[0]).unwrap();
        assert_eq!(event["batch_seq"], 1);
        let updates = event["updates"].as_array().unwrap();
        assert_eq!(updates.len(), 2, "hangup must be filtered out");
        assert_eq!(updates[1]["command"]["type"], "computer.label");
        assert_eq!(updates[1]["input_video_capture_ntp_ms"], 600);

        agent.forget_session("decision-session");
        assert!(agent.state.lock().unwrap().sessions.is_empty());
    }

    #[tokio::test]
    async fn test_http_decision_agent_discards_stale_response_and_handles_service_down() {
        let reply = json!({
            "commands": [{"type":"computer.label","text":"late old response"}],
            "model": "valen-cua-preview-v2"
        });
        let (endpoint, mock) = start_mock(reply).await;
        mock.delay_ms.store(150, Ordering::SeqCst);
        let agent = HttpDecisionAgent::new(DecisionAgentConfig {
            endpoint,
            request_timeout: Duration::from_secs(2),
            max_gop_bytes: 1024 * 1024,
        })
        .unwrap();
        let frames = FrameIndex::new();
        let mut core = SessionCore::new("stale-session");
        core.on_channel_open();
        core.on_client_message(&instruction_event("first", "e1"), false, &frames, &agent);
        core.on_video_access_unit(
            FrameTiming {
                capture_ms: 500,
                elapsed_us: 1,
            },
            Arc::from(idr_au()),
            &frames,
            &agent,
        );
        let _ = wait_requests(&mock, 1).await;

        // New instruction while the first request is still in flight.
        core.on_client_message(&instruction_event("second", "e2"), false, &frames, &agent);
        tokio::time::sleep(Duration::from_millis(250)).await;
        assert!(
            agent.poll("stale-session").is_empty(),
            "stale model output must not be queued"
        );

        // Service down: no panic, no command, next new instruction still works
        // once the service recovers (tested via a fresh agent below).
        let dead_agent = HttpDecisionAgent::new(DecisionAgentConfig {
            endpoint: "http://127.0.0.1:9/v1/decide".to_owned(),
            request_timeout: Duration::from_millis(300),
            max_gop_bytes: 1024 * 1024,
        })
        .unwrap();
        let frames2 = FrameIndex::new();
        let mut core2 = SessionCore::new("down-session");
        core2.on_channel_open();
        core2.on_client_message(
            &instruction_event("click", "e1"),
            false,
            &frames2,
            &dead_agent,
        );
        let _ = core2.on_video_access_unit(
            FrameTiming {
                capture_ms: 700,
                elapsed_us: 1,
            },
            Arc::from(idr_au()),
            &frames2,
            &dead_agent,
        );
        tokio::time::sleep(Duration::from_millis(450)).await;
        assert!(dead_agent.poll("down-session").is_empty());
        assert_eq!(core2.phase(), SessionPhase::Active);
    }
}
