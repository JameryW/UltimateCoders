//! Skydive-shaped realtime signaling, data-channel events and command stream.
//!
//! Everything here is transport independent and validates untrusted JSON
//! before it reaches session state. The rules follow the observed Skydive
//! contract: strict JSON (duplicate keys and non-finite numbers rejected),
//! bounded messages, frame-referenced commands, monotonic command batches and
//! safety-check gating.

use std::collections::{HashMap, HashSet};
use std::fmt;

use serde::de::{self, Deserialize, Deserializer, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Number, Value};
use thiserror::Error;

pub const MAX_SIGNAL_BODY_BYTES: usize = 1_048_576;
pub const MAX_EVENT_BYTES: usize = 65_536;
pub const MAX_INSTRUCTION_UTF16: usize = 8_192;
pub const MAX_EVENT_ID_CHARS: usize = 256;
pub const MAX_UPDATES_PER_BATCH: usize = 128;
pub const MAX_PREVIEW_TEXT_UTF16: usize = 8_192;
pub const MAX_PREVIEW_INK_POINTS: usize = 4_096;
pub const MAX_PENDING_PREVIEWS: usize = 128;
pub const MAX_COMPLETED_COMMANDS: usize = 65_536;
pub const MAX_CAPTURE_REFERENCE: u64 = 1 << 53;
pub const SKYDIVE_SESSION_TYPE: &str = "skydive";
pub const TERMINAL_COMMANDS: [&str; 2] = ["computer.stop", "computer.hangup"];
pub const TEXT_PREVIEW_COMMANDS: [&str; 3] = ["computer.text", "computer.label", "computer.ink"];

/// A protocol violation. Messages never include raw peer payloads.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
#[error("{0}")]
pub struct ProtocolError(pub String);

impl ProtocolError {
    pub fn new(message: impl Into<String>) -> Self {
        Self(message.into())
    }
}

fn perr<T>(message: impl Into<String>) -> Result<T, ProtocolError> {
    Err(ProtocolError::new(message))
}

/// Session close reasons observed on the peer-to-client data channel.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CloseReason {
    ClientClosed,
    ServerClosed,
    ProtocolError,
    Expired,
}

impl CloseReason {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::ClientClosed => "client_closed",
            Self::ServerClosed => "server_closed",
            Self::ProtocolError => "protocol_error",
            Self::Expired => "expired",
        }
    }
}

// ── Strict JSON ────────────────────────────────────────────────────────────

struct StrictValue(Value);

impl<'de> Deserialize<'de> for StrictValue {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        deserializer.deserialize_any(StrictValueVisitor)
    }
}

struct StrictValueVisitor;

impl<'de> Visitor<'de> for StrictValueVisitor {
    type Value = StrictValue;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("a JSON value")
    }

    fn visit_bool<E>(self, value: bool) -> Result<Self::Value, E> {
        Ok(StrictValue(Value::Bool(value)))
    }

    fn visit_i64<E>(self, value: i64) -> Result<Self::Value, E> {
        Ok(StrictValue(Value::Number(Number::from(value))))
    }

    fn visit_u64<E>(self, value: u64) -> Result<Self::Value, E> {
        Ok(StrictValue(Value::Number(Number::from(value))))
    }

    fn visit_f64<E>(self, value: f64) -> Result<Self::Value, E>
    where
        E: de::Error,
    {
        Number::from_f64(value)
            .map(|number| StrictValue(Value::Number(number)))
            .ok_or_else(|| E::custom("non-finite number"))
    }

    fn visit_str<E>(self, value: &str) -> Result<Self::Value, E> {
        Ok(StrictValue(Value::String(value.to_owned())))
    }

    fn visit_string<E>(self, value: String) -> Result<Self::Value, E> {
        Ok(StrictValue(Value::String(value)))
    }

    fn visit_unit<E>(self) -> Result<Self::Value, E> {
        Ok(StrictValue(Value::Null))
    }

    fn visit_none<E>(self) -> Result<Self::Value, E> {
        Ok(StrictValue(Value::Null))
    }

    fn visit_some<D>(self, deserializer: D) -> Result<Self::Value, D::Error>
    where
        D: Deserializer<'de>,
    {
        StrictValue::deserialize(deserializer)
    }

    fn visit_seq<A>(self, mut seq: A) -> Result<Self::Value, A::Error>
    where
        A: SeqAccess<'de>,
    {
        let mut values = Vec::new();
        while let Some(StrictValue(value)) = seq.next_element::<StrictValue>()? {
            values.push(value);
        }
        Ok(StrictValue(Value::Array(values)))
    }

    fn visit_map<A>(self, mut map: A) -> Result<Self::Value, A::Error>
    where
        A: MapAccess<'de>,
    {
        let mut seen: HashSet<String> = HashSet::new();
        let mut object = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if !seen.insert(key.clone()) {
                return Err(de::Error::custom("duplicate key"));
            }
            let StrictValue(value) = map.next_value::<StrictValue>()?;
            object.insert(key, value);
        }
        Ok(StrictValue(Value::Object(object)))
    }
}

/// Parse JSON while rejecting duplicate object keys and non-finite numbers.
pub fn parse_json_strict(input: &[u8]) -> Result<Value, ProtocolError> {
    serde_json::from_slice::<StrictValue>(input)
        .map(|value| value.0)
        .map_err(|error| ProtocolError::new(format!("invalid JSON: {error}")))
}

// ── Shared validators ──────────────────────────────────────────────────────

pub fn validate_identifier(value: &str) -> Result<(), ProtocolError> {
    if value.trim().is_empty() || value.chars().count() > MAX_EVENT_ID_CHARS {
        return Err(ProtocolError::new("invalid event identifier"));
    }
    Ok(())
}

fn validate_command_type(value: &str) -> Result<(), ProtocolError> {
    validate_identifier(value).map_err(|_| ProtocolError::new("invalid command type"))
}

/// Validate instruction text: non-blank and at most 8192 UTF-16 code units.
pub fn validate_instruction_text(text: &str) -> Result<(), ProtocolError> {
    if text.trim().is_empty() {
        return perr("instruction must not be blank");
    }
    if utf16_len(text) > MAX_INSTRUCTION_UTF16 {
        return perr("instruction exceeds 8192 UTF-16 code units");
    }
    Ok(())
}

pub fn utf16_len(value: &str) -> usize {
    value.encode_utf16().count()
}

fn nonblank_str<'a>(object: &'a Map<String, Value>, field: &str) -> Option<&'a str> {
    object
        .get(field)
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
}

fn sdp_has_media(sdp: &str, kind: &str) -> bool {
    let prefix = format!("m={kind} ");
    sdp.lines().any(|line| line.trim_end().starts_with(&prefix))
}

// ── Signaling (`POST /realtime/sd`) ───────────────────────────────────────

/// Validated signaling body. Session metadata is kept opaque so provider
/// fields (context, history, computer, state_snapshot, ...) pass through
/// without the gateway parsing or logging their contents.
#[derive(Debug, Clone)]
pub struct SignalRequest {
    pub session_type: String,
    pub session_metadata: Value,
    pub offer_sdp: String,
    pub data_channel_id: Option<u16>,
    pub instant_connect: Option<bool>,
}

impl SignalRequest {
    pub fn parse(body: &[u8]) -> Result<Self, ProtocolError> {
        if body.is_empty() {
            return perr("empty session offer");
        }
        if body.len() > MAX_SIGNAL_BODY_BYTES {
            return perr("session offer exceeds 1048576 bytes");
        }

        let value = parse_json_strict(body)?;
        let root = value
            .as_object()
            .ok_or_else(|| ProtocolError::new("session offer must be a JSON object"))?;
        let session = root
            .get("session")
            .and_then(Value::as_object)
            .ok_or_else(|| ProtocolError::new("missing session object"))?;
        let session_type = nonblank_str(session, "type")
            .ok_or_else(|| ProtocolError::new("missing session type"))?
            .to_owned();
        if session_type != SKYDIVE_SESSION_TYPE {
            return perr("unsupported session type");
        }

        let transport = root
            .get("transport")
            .and_then(Value::as_object)
            .ok_or_else(|| ProtocolError::new("missing transport object"))?;
        if transport.get("type").and_then(Value::as_str) != Some("webrtc") {
            return perr("unsupported transport type");
        }
        let offer_sdp = transport
            .get("sdp")
            .and_then(Value::as_str)
            .filter(|sdp| !sdp.trim().is_empty())
            .ok_or_else(|| ProtocolError::new("missing WebRTC offer SDP"))?
            .to_owned();
        if !sdp_has_media(&offer_sdp, "application") {
            return perr("offer must include an application data channel");
        }

        let data_channel_id = match transport.get("dcid") {
            None | Some(Value::Null) => None,
            Some(Value::Number(number)) => {
                let Some(id) = number.as_u64() else {
                    return perr("invalid negotiated channel id");
                };
                if id >= 65_535 {
                    return perr("invalid negotiated channel id");
                }
                Some(id as u16)
            }
            Some(_) => return perr("invalid negotiated channel id"),
        };
        let instant_connect = match transport.get("instant_connect") {
            None | Some(Value::Null) => None,
            Some(Value::Bool(value)) => Some(*value),
            Some(_) => return perr("instant_connect must be a boolean"),
        };

        Ok(Self {
            session_type,
            session_metadata: Value::Object(session.clone()),
            offer_sdp,
            data_channel_id,
            instant_connect,
        })
    }

    pub fn context(&self) -> Option<&str> {
        self.session_metadata.get("context").and_then(Value::as_str)
    }

    pub fn frame_telemetry(&self) -> bool {
        self.session_metadata
            .get("frame_telemetry")
            .and_then(Value::as_bool)
            .unwrap_or(false)
    }
}

/// Successful `201 Created` response body (`transport.sdp` is the answer).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SignalAnswer {
    pub session_id: String,
    pub answer_sdp: String,
}

impl SignalAnswer {
    pub fn to_json(&self) -> Value {
        serde_json::json!({
            "session": { "id": self.session_id },
            "transport": { "type": "webrtc", "sdp": self.answer_sdp }
        })
    }
}

// ── Client → peer data-channel events ──────────────────────────────────────

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CommandResultStatus {
    Succeeded,
    Failed,
    Skipped,
}

impl CommandResultStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Succeeded => "succeeded",
            Self::Failed => "failed",
            Self::Skipped => "skipped",
        }
    }

    fn parse(value: &str) -> Option<Self> {
        match value {
            "succeeded" => Some(Self::Succeeded),
            "failed" => Some(Self::Failed),
            "skipped" => Some(Self::Skipped),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct CommandResult {
    pub command_id: String,
    pub status: CommandResultStatus,
    pub code: Option<String>,
    pub timestamp: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum ClientEvent {
    InputTextAppend {
        event_id: String,
        text: String,
        submission_id: Option<String>,
    },
    ComputerCommandResults {
        event_id: String,
        held_modifiers: Vec<String>,
        results: Vec<CommandResult>,
    },
    ToolResultSubmit {
        event_id: String,
        call_id: String,
        status: String,
        output: String,
    },
    SessionClose {
        event_id: String,
    },
    TelemetryReport {
        event_id: String,
        record_count: usize,
    },
}

impl ClientEvent {
    pub fn event_id(&self) -> &str {
        match self {
            Self::InputTextAppend { event_id, .. }
            | Self::ComputerCommandResults { event_id, .. }
            | Self::ToolResultSubmit { event_id, .. }
            | Self::SessionClose { event_id }
            | Self::TelemetryReport { event_id, .. } => event_id,
        }
    }
}

/// Parse and validate one UTF-8 JSON text event from the data channel.
pub fn parse_client_event(bytes: &[u8], binary: bool) -> Result<ClientEvent, ProtocolError> {
    if binary {
        return perr("binary data channel messages are not supported");
    }
    if bytes.len() > MAX_EVENT_BYTES {
        return perr("event exceeds 65536 bytes");
    }
    let value = parse_json_strict(bytes)?;
    let object = value
        .as_object()
        .ok_or_else(|| ProtocolError::new("event must be a JSON object"))?;
    let event_type = object
        .get("type")
        .and_then(Value::as_str)
        .ok_or_else(|| ProtocolError::new("missing event type"))?;
    let event_id = nonblank_str(object, "event_id")
        .ok_or_else(|| ProtocolError::new("invalid event identifier"))?
        .to_owned();
    validate_identifier(&event_id)?;

    match event_type {
        "input.text.append" => {
            if object.get("source").and_then(Value::as_str) != Some("typed") {
                return perr("input source must be typed");
            }
            let text = object
                .get("text")
                .and_then(Value::as_str)
                .ok_or_else(|| ProtocolError::new("instruction must be a string"))?;
            validate_instruction_text(text)?;
            let submission_id = match object.get("submission_id") {
                None => None,
                Some(Value::String(id)) => {
                    validate_identifier(id)?;
                    Some(id.clone())
                }
                Some(_) => return perr("invalid submission identifier"),
            };
            Ok(ClientEvent::InputTextAppend {
                event_id,
                text: text.to_owned(),
                submission_id,
            })
        }
        "computer.command.results" => {
            let held_modifiers = match object.get("held_modifiers") {
                None => Vec::new(),
                Some(Value::Array(items)) => {
                    if !items.is_empty() {
                        return perr("held_modifiers must be empty");
                    }
                    Vec::new()
                }
                Some(_) => return perr("held_modifiers must be an array"),
            };
            let results_value = object
                .get("results")
                .and_then(Value::as_array)
                .ok_or_else(|| ProtocolError::new("results must be an array"))?;
            if results_value.is_empty() {
                return perr("results must not be empty");
            }
            if results_value.len() > MAX_UPDATES_PER_BATCH {
                return perr("too many command results");
            }
            let mut results = Vec::with_capacity(results_value.len());
            for item in results_value {
                results.push(parse_command_result(item)?);
            }
            Ok(ClientEvent::ComputerCommandResults {
                event_id,
                held_modifiers,
                results,
            })
        }
        "tool.result.submit" => {
            let call_id = nonblank_str(object, "call_id")
                .ok_or_else(|| ProtocolError::new("invalid tool call identifier"))?
                .to_owned();
            validate_identifier(&call_id)?;
            if object.get("status").and_then(Value::as_str) != Some("failed") {
                return perr("tool result status must be failed");
            }
            let output = object
                .get("output")
                .and_then(Value::as_str)
                .ok_or_else(|| ProtocolError::new("tool result output must be a string"))?;
            if output.len() > MAX_EVENT_BYTES {
                return perr("tool result output is too large");
            }
            Ok(ClientEvent::ToolResultSubmit {
                event_id,
                call_id,
                status: "failed".to_owned(),
                output: output.to_owned(),
            })
        }
        "session.close" => Ok(ClientEvent::SessionClose { event_id }),
        "telemetry.report" => {
            let records = object
                .get("records")
                .and_then(Value::as_array)
                .ok_or_else(|| ProtocolError::new("telemetry records must be an array"))?;
            if !records.iter().all(Value::is_object) {
                return perr("telemetry records must be objects");
            }
            Ok(ClientEvent::TelemetryReport {
                event_id,
                record_count: records.len(),
            })
        }
        _ => perr("unsupported session event"),
    }
}

fn parse_command_result(value: &Value) -> Result<CommandResult, ProtocolError> {
    let object = value
        .as_object()
        .ok_or_else(|| ProtocolError::new("command result must be an object"))?;
    let command_id = nonblank_str(object, "command_id")
        .ok_or_else(|| ProtocolError::new("invalid command identifier"))?
        .to_owned();
    validate_identifier(&command_id)?;
    let status = object
        .get("status")
        .and_then(Value::as_str)
        .and_then(CommandResultStatus::parse)
        .ok_or_else(|| ProtocolError::new("unknown command result status"))?;
    let code = match object.get("code") {
        None => None,
        Some(Value::String(code)) => {
            validate_identifier(code)?;
            Some(code.clone())
        }
        Some(_) => return perr("invalid command result code"),
    };
    let timestamp = match object.get("timestamp") {
        None => None,
        Some(Value::Number(number)) if status == CommandResultStatus::Succeeded => {
            let timestamp = number
                .as_f64()
                .filter(|value| value.is_finite())
                .ok_or_else(|| ProtocolError::new("timestamp must be finite"))?;
            Some(timestamp)
        }
        Some(_) => return perr("only succeeded results may carry a timestamp"),
    };
    Ok(CommandResult {
        command_id,
        status,
        code,
        timestamp,
    })
}

// ── Peer → client command updates and stream validation ───────────────────

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeltaField {
    Text,
    Points,
}

impl DeltaField {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Text => "text",
            Self::Points => "points",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum DeltaAppend {
    Text(String),
    Points(Vec<String>),
}

/// An outbound command stream update produced by a [`crate::CommandAgent`].
#[derive(Debug, Clone, PartialEq)]
pub enum CommandUpdate {
    Begin {
        command_id: String,
        command_type: Option<String>,
        capture_ms: Option<u64>,
    },
    Delta {
        command_id: String,
        field: DeltaField,
        append: DeltaAppend,
        capture_ms: Option<u64>,
    },
    Ready {
        command_id: String,
        command_type: Option<String>,
        command: Option<Value>,
        capture_ms: Option<u64>,
    },
    Cancelled {
        command_id: String,
        capture_ms: Option<u64>,
    },
}

impl CommandUpdate {
    pub fn begin(
        command_id: impl Into<String>,
        command_type: Option<String>,
        capture_ms: Option<u64>,
    ) -> Self {
        Self::Begin {
            command_id: command_id.into(),
            command_type,
            capture_ms,
        }
    }

    pub fn delta_text(
        command_id: impl Into<String>,
        append: impl Into<String>,
        capture_ms: Option<u64>,
    ) -> Self {
        Self::Delta {
            command_id: command_id.into(),
            field: DeltaField::Text,
            append: DeltaAppend::Text(append.into()),
            capture_ms,
        }
    }

    pub fn delta_points(
        command_id: impl Into<String>,
        append: Vec<String>,
        capture_ms: Option<u64>,
    ) -> Self {
        Self::Delta {
            command_id: command_id.into(),
            field: DeltaField::Points,
            append: DeltaAppend::Points(append),
            capture_ms,
        }
    }

    pub fn ready(
        command_id: impl Into<String>,
        command_type: impl Into<String>,
        command: Value,
        capture_ms: Option<u64>,
    ) -> Self {
        Self::Ready {
            command_id: command_id.into(),
            command_type: Some(command_type.into()),
            command: Some(command),
            capture_ms,
        }
    }

    pub fn cancelled(command_id: impl Into<String>, capture_ms: Option<u64>) -> Self {
        Self::Cancelled {
            command_id: command_id.into(),
            capture_ms,
        }
    }

    pub fn command_id(&self) -> &str {
        match self {
            Self::Begin { command_id, .. }
            | Self::Delta { command_id, .. }
            | Self::Ready { command_id, .. }
            | Self::Cancelled { command_id, .. } => command_id,
        }
    }

    fn capture_ms(&self) -> Option<u64> {
        match self {
            Self::Begin { capture_ms, .. }
            | Self::Delta { capture_ms, .. }
            | Self::Ready { capture_ms, .. }
            | Self::Cancelled { capture_ms, .. } => *capture_ms,
        }
    }
}

/// A validated outbound update. The wire JSON is kept separate from the
/// validation result so callers can enqueue already-checked batches.
#[derive(Debug, Clone, PartialEq)]
pub enum ValidatedUpdate {
    Begin {
        command_id: String,
        command_type: Option<String>,
        capture_ms: Option<u64>,
    },
    Delta {
        command_id: String,
        field: DeltaField,
        append: DeltaAppend,
        capture_ms: Option<u64>,
    },
    Ready {
        command_id: String,
        command_type: String,
        original_command_type: Option<String>,
        command: Value,
        capture_ms: Option<u64>,
        effective_capture_ms: Option<u64>,
    },
    Cancelled {
        command_id: String,
        capture_ms: Option<u64>,
    },
}

impl ValidatedUpdate {
    pub fn command_id(&self) -> &str {
        match self {
            Self::Begin { command_id, .. }
            | Self::Delta { command_id, .. }
            | Self::Ready { command_id, .. }
            | Self::Cancelled { command_id, .. } => command_id,
        }
    }

    /// Serialize to the Skydive wire update object.
    pub fn to_json(&self) -> Value {
        let mut object = Map::new();
        match self {
            Self::Begin {
                command_id,
                command_type,
                capture_ms,
            } => {
                object.insert("op".into(), Value::String("begin".into()));
                object.insert("command_id".into(), Value::String(command_id.clone()));
                if let Some(kind) = command_type {
                    object.insert("command_type".into(), Value::String(kind.clone()));
                }
                if let Some(stamp) = capture_ms {
                    object.insert("input_video_capture_ntp_ms".into(), Value::from(*stamp));
                }
            }
            Self::Delta {
                command_id,
                field,
                append,
                capture_ms,
            } => {
                object.insert("op".into(), Value::String("delta".into()));
                object.insert("command_id".into(), Value::String(command_id.clone()));
                object.insert("field".into(), Value::String(field.as_str().into()));
                match append {
                    DeltaAppend::Text(text) => {
                        object.insert("append".into(), Value::String(text.clone()));
                    }
                    DeltaAppend::Points(points) => {
                        object.insert(
                            "append".into(),
                            Value::Array(points.iter().cloned().map(Value::String).collect()),
                        );
                    }
                }
                if let Some(stamp) = capture_ms {
                    object.insert("input_video_capture_ntp_ms".into(), Value::from(*stamp));
                }
            }
            Self::Ready {
                command_id,
                original_command_type,
                command,
                capture_ms,
                ..
            } => {
                object.insert("op".into(), Value::String("ready".into()));
                object.insert("command_id".into(), Value::String(command_id.clone()));
                if let Some(kind) = original_command_type {
                    object.insert("command_type".into(), Value::String(kind.clone()));
                }
                object.insert("command".into(), command.clone());
                if let Some(stamp) = capture_ms {
                    object.insert("input_video_capture_ntp_ms".into(), Value::from(*stamp));
                }
            }
            Self::Cancelled {
                command_id,
                capture_ms,
            } => {
                object.insert("op".into(), Value::String("cancelled".into()));
                object.insert("command_id".into(), Value::String(command_id.clone()));
                if let Some(stamp) = capture_ms {
                    object.insert("input_video_capture_ntp_ms".into(), Value::from(*stamp));
                }
            }
        }
        Value::Object(object)
    }
}

#[derive(Debug, Clone)]
struct Preview {
    kind: Option<String>,
    capture_ms: Option<u64>,
    text_units: usize,
    points: usize,
}

/// Single-consumer command stream state machine.
///
/// It validates the peer-to-client `computer.commands` stream (batch sequence,
/// preview lifecycle, limits and frame references), tracks completed command
/// ids so they can never be reused, and enforces safety-check gating.
#[derive(Debug, Clone, Default)]
pub struct CommandStream {
    pending: HashMap<String, Preview>,
    pending_order: Vec<String>,
    completed: HashSet<String>,
    last_batch_seq: Option<u64>,
    safety_check: Option<String>,
}

impl CommandStream {
    pub fn new() -> Self {
        Self::default()
    }

    /// Validate and commit an outbound command batch transactionally: on error
    /// no stream state changes.
    pub fn apply_outbound_batch(
        &mut self,
        batch_seq: u64,
        updates: &[CommandUpdate],
    ) -> Result<Vec<ValidatedUpdate>, ProtocolError> {
        let mut draft = self.clone();
        let validated = draft.validate_batch(batch_seq, updates)?;
        *self = draft;
        Ok(validated)
    }

    fn validate_batch(
        &mut self,
        batch_seq: u64,
        updates: &[CommandUpdate],
    ) -> Result<Vec<ValidatedUpdate>, ProtocolError> {
        if self.safety_check.is_some() {
            return perr("commands during safety check");
        }
        if updates.len() > MAX_UPDATES_PER_BATCH {
            return perr("too many updates in command batch");
        }
        if let Some(last) = self.last_batch_seq {
            if last.checked_add(1) != Some(batch_seq) {
                return perr("command batch sequence must advance by one");
            }
        }
        self.last_batch_seq = Some(batch_seq);

        let mut validated = Vec::with_capacity(updates.len());
        for update in updates {
            validated.push(self.validate_update(update)?);
        }
        Ok(validated)
    }

    fn validate_update(
        &mut self,
        update: &CommandUpdate,
    ) -> Result<ValidatedUpdate, ProtocolError> {
        let id = update.command_id();
        validate_identifier(id)?;
        if let Some(stamp) = update.capture_ms() {
            if stamp == 0 || stamp >= MAX_CAPTURE_REFERENCE {
                return perr("invalid frame reference");
            }
        }
        if self.completed.contains(id) {
            return perr("command already ended");
        }

        match update {
            CommandUpdate::Begin {
                command_id,
                command_type,
                capture_ms,
            } => {
                if let Some(kind) = command_type {
                    validate_command_type(kind)?;
                }
                if self.pending.contains_key(command_id) {
                    return perr("duplicate command begin");
                }
                if self.pending.len() >= MAX_PENDING_PREVIEWS {
                    return perr("too many pending commands");
                }
                self.pending.insert(
                    command_id.clone(),
                    Preview {
                        kind: command_type.clone(),
                        capture_ms: *capture_ms,
                        text_units: 0,
                        points: 0,
                    },
                );
                self.pending_order.push(command_id.clone());
                Ok(ValidatedUpdate::Begin {
                    command_id: command_id.clone(),
                    command_type: command_type.clone(),
                    capture_ms: *capture_ms,
                })
            }
            CommandUpdate::Delta {
                command_id,
                field,
                append,
                capture_ms,
            } => {
                let Some(preview) = self.pending.get_mut(command_id) else {
                    return perr("delta without begin");
                };
                match (field, append) {
                    (DeltaField::Text, DeltaAppend::Text(fragment)) => {
                        if let Some(kind) = &preview.kind {
                            if !is_text_preview_kind(kind) {
                                return perr("invalid text preview for command type");
                            }
                        }
                        let added = utf16_len(fragment);
                        let total = preview
                            .text_units
                            .checked_add(added)
                            .ok_or_else(|| ProtocolError::new("text preview limit exceeded"))?;
                        if total > MAX_PREVIEW_TEXT_UTF16 {
                            return perr("text preview limit exceeded");
                        }
                        preview.text_units = total;
                    }
                    (DeltaField::Points, DeltaAppend::Points(points)) => {
                        if preview.kind.as_deref() != Some("computer.ink") {
                            return perr("points preview requires computer.ink");
                        }
                        let total = preview
                            .points
                            .checked_add(points.len())
                            .ok_or_else(|| ProtocolError::new("ink preview limit exceeded"))?;
                        if total > MAX_PREVIEW_INK_POINTS {
                            return perr("ink preview limit exceeded");
                        }
                        preview.points = total;
                    }
                    _ => return perr("delta field and append do not match"),
                }
                Ok(ValidatedUpdate::Delta {
                    command_id: command_id.clone(),
                    field: *field,
                    append: append.clone(),
                    capture_ms: *capture_ms,
                })
            }
            CommandUpdate::Ready {
                command_id,
                command_type,
                command,
                capture_ms,
            } => {
                let Some(command) = command.as_ref() else {
                    return perr("ready update requires a command");
                };
                let Some(command_object) = command.as_object() else {
                    return perr("ready command must be an object");
                };
                let kind = nonblank_str(command_object, "type")
                    .ok_or_else(|| ProtocolError::new("ready command requires a type"))?
                    .to_owned();
                validate_command_type(&kind)?;
                if let Some(declared) = command_type {
                    validate_command_type(declared)?;
                    if declared != &kind {
                        return perr("conflicting command type");
                    }
                }
                let previous = self.pending.remove(command_id);
                if let Some(previous) = &previous {
                    if let Some(preview_kind) = &previous.kind {
                        if preview_kind != &kind {
                            return perr("preview and ready command types differ");
                        }
                    }
                    if previous.text_units > 0 && !is_text_preview_kind(&kind) {
                        return perr("preview and ready command types differ");
                    }
                }
                let effective_capture_ms =
                    capture_ms.or(previous.as_ref().and_then(|p| p.capture_ms));
                if !is_terminal_command(&kind) && effective_capture_ms.is_none() {
                    return perr("non-terminal command requires a frame reference");
                }
                if self.completed.len() >= MAX_COMPLETED_COMMANDS {
                    return perr("command limit reached");
                }
                self.completed.insert(command_id.clone());
                Ok(ValidatedUpdate::Ready {
                    command_id: command_id.clone(),
                    command_type: kind,
                    original_command_type: command_type.clone(),
                    command: command.clone(),
                    capture_ms: *capture_ms,
                    effective_capture_ms,
                })
            }
            CommandUpdate::Cancelled {
                command_id,
                capture_ms,
            } => {
                self.pending.remove(command_id);
                if self.completed.len() >= MAX_COMPLETED_COMMANDS {
                    return perr("command limit reached");
                }
                self.completed.insert(command_id.clone());
                Ok(ValidatedUpdate::Cancelled {
                    command_id: command_id.clone(),
                    capture_ms: *capture_ms,
                })
            }
        }
    }

    /// Begin a safety check. Overlapping checks are rejected.
    pub fn begin_safety(&mut self, check_id: &str) -> Result<(), ProtocolError> {
        validate_identifier(check_id)?;
        if self.safety_check.is_some() {
            return perr("overlapping safety checks");
        }
        self.safety_check = Some(check_id.to_owned());
        Ok(())
    }

    /// End the active safety check. Only the matching check id with outcome
    /// `"allowed"` resumes commands.
    pub fn finish_safety(&mut self, check_id: &str, outcome: &str) -> Result<(), ProtocolError> {
        validate_identifier(check_id)?;
        match self.safety_check.as_deref() {
            None => perr("no active safety check"),
            Some(active) if active != check_id => perr("safety check mismatch"),
            Some(_) if outcome != "allowed" => perr("safety check did not allow execution"),
            Some(_) => {
                self.safety_check = None;
                Ok(())
            }
        }
    }

    pub fn safety_check(&self) -> Option<&str> {
        self.safety_check.as_deref()
    }

    pub fn is_safety_active(&self) -> bool {
        self.safety_check.is_some()
    }

    pub fn last_batch_seq(&self) -> Option<u64> {
        self.last_batch_seq
    }

    pub fn pending_count(&self) -> usize {
        self.pending.len()
    }

    pub fn completed_count(&self) -> usize {
        self.completed.len()
    }

    pub fn is_completed(&self, command_id: &str) -> bool {
        self.completed.contains(command_id)
    }

    /// Ids of streaming commands that have begun but not reached ready or
    /// cancelled, in begin order.
    pub fn pending_command_ids(&self) -> Vec<String> {
        self.pending_order
            .iter()
            .filter(|id| self.pending.contains_key(*id))
            .cloned()
            .collect()
    }
}

pub fn is_terminal_command(kind: &str) -> bool {
    TERMINAL_COMMANDS.contains(&kind)
}

pub fn is_text_preview_kind(kind: &str) -> bool {
    TEXT_PREVIEW_COMMANDS.contains(&kind)
}

// ── Outbound JSON builders ─────────────────────────────────────────────────

pub fn session_created_json(session_id: &str, state_revision: u64) -> String {
    serde_json::json!({
        "type": "session.created",
        "session": { "id": session_id, "state_revision": state_revision }
    })
    .to_string()
}

pub fn input_accepted_json(client_event_id: &str, submission_id: Option<&str>) -> String {
    let mut object = Map::new();
    object.insert("type".into(), Value::String("input.accepted".into()));
    object.insert(
        "delivery".into(),
        Value::String("inference_transport".into()),
    );
    object.insert(
        "client_event_id".into(),
        Value::String(client_event_id.to_owned()),
    );
    if let Some(submission_id) = submission_id {
        object.insert(
            "submission_id".into(),
            Value::String(submission_id.to_owned()),
        );
    }
    Value::Object(object).to_string()
}

pub fn computer_commands_json(batch_seq: u64, updates: &[ValidatedUpdate]) -> String {
    serde_json::json!({
        "type": "computer.commands",
        "batch_seq": batch_seq,
        "updates": updates.iter().map(ValidatedUpdate::to_json).collect::<Vec<_>>()
    })
    .to_string()
}

pub fn gateway_error_json(code: &str, message: &str, client_event_id: Option<&str>) -> String {
    let mut error = Map::new();
    error.insert("code".into(), Value::String(code.to_owned()));
    error.insert("message".into(), Value::String(message.to_owned()));
    if let Some(event_id) = client_event_id {
        error.insert("client_event_id".into(), Value::String(event_id.to_owned()));
    }
    serde_json::json!({ "type": "error", "error": error }).to_string()
}

pub fn session_closed_json(reason: CloseReason) -> String {
    serde_json::json!({ "type": "session.closed", "reason": reason.as_str() }).to_string()
}

pub fn safety_started_json(check_id: &str) -> String {
    serde_json::json!({
        "type": "computer.safety.started",
        "check_id": check_id
    })
    .to_string()
}

pub fn safety_finished_json(check_id: &str, outcome: &str) -> String {
    serde_json::json!({
        "type": "computer.safety.finished",
        "check_id": check_id,
        "outcome": outcome
    })
    .to_string()
}

/// Serialize command results as sent by an environment/client.
pub fn computer_results_json(event_id: &str, results: &[CommandResult]) -> String {
    let values: Vec<Value> = results
        .iter()
        .map(|result| {
            let mut object = Map::new();
            object.insert(
                "command_id".into(),
                Value::String(result.command_id.clone()),
            );
            object.insert(
                "status".into(),
                Value::String(result.status.as_str().into()),
            );
            if let Some(code) = &result.code {
                object.insert("code".into(), Value::String(code.clone()));
            }
            if let Some(timestamp) = result.timestamp {
                if let Some(number) = Number::from_f64(timestamp) {
                    object.insert("timestamp".into(), Value::Number(number));
                }
            }
            Value::Object(object)
        })
        .collect();
    serde_json::json!({
        "type": "computer.command.results",
        "event_id": event_id,
        "held_modifiers": [],
        "results": values
    })
    .to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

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

    fn signal_body_skeleton(extra_transport: &str) -> String {
        format!(
            r#"{{"session":{{"type":"skydive","context":"desktop"}},"transport":{{"type":"webrtc","sdp":{} {extra_transport}}}}}"#,
            serde_json::to_string(MINIMAL_SDP).unwrap()
        )
    }

    fn begin(id: &str, kind: &str, stamp: Option<u64>) -> CommandUpdate {
        CommandUpdate::begin(id, Some(kind.to_string()), stamp)
    }

    fn ready(id: &str, kind: &str, stamp: Option<u64>) -> CommandUpdate {
        CommandUpdate::ready(
            id,
            kind,
            serde_json::json!({"type": kind, "text": "hello"}),
            stamp,
        )
    }

    #[test]
    fn test_strict_json_rejects_duplicate_keys_and_nonfinite() {
        assert!(parse_json_strict(br#"{"a":1,"a":2}"#).is_err());
        assert!(parse_json_strict(br#"{"a":{"b":1,"b":2}}"#).is_err());
        assert!(parse_json_strict(br#"{"a":NaN}"#).is_err());
        assert!(parse_json_strict(br#"{"a":Infinity}"#).is_err());
        assert!(parse_json_strict(br#"{"a":1} trailing"#).is_err());
        let parsed = parse_json_strict(br#"{"a":[1,true,null,"x"],"b":{"c":1.5}}"#).unwrap();
        assert_eq!(parsed["a"][3], "x");
        assert_eq!(parsed["b"]["c"], 1.5);
    }

    #[test]
    fn test_signal_request_parses_minimal_skydive_offer() {
        let body = signal_body_skeleton(r#","dcid":0,"instant_connect":true"#);
        let request = SignalRequest::parse(body.as_bytes()).unwrap();
        assert_eq!(request.session_type, "skydive");
        assert_eq!(request.data_channel_id, Some(0));
        assert_eq!(request.instant_connect, Some(true));
        assert_eq!(request.context(), Some("desktop"));
        assert!(!request.frame_telemetry());
        assert_eq!(request.offer_sdp, MINIMAL_SDP);
    }

    #[test]
    fn test_signal_request_rejects_invalid_shapes_and_bounds() {
        assert!(SignalRequest::parse(&[]).is_err());
        assert!(SignalRequest::parse(&vec![b'x'; MAX_SIGNAL_BODY_BYTES + 1]).is_err());
        let wrong_type = signal_body_skeleton("").replace("skydive", "other");
        assert!(SignalRequest::parse(wrong_type.as_bytes()).is_err());
        let wrong_transport = signal_body_skeleton("").replace("\"webrtc\"", "\"websocket\"");
        assert!(SignalRequest::parse(wrong_transport.as_bytes()).is_err());
        for extra in [
            r#","dcid":65535"#,
            r#","dcid":-1"#,
            r#","dcid":1.5"#,
            r#","dcid":"0""#,
            r#","instant_connect":1"#,
            r#","instant_connect":"yes""#,
        ] {
            let body = signal_body_skeleton(extra);
            assert!(
                SignalRequest::parse(body.as_bytes()).is_err(),
                "must reject {extra}"
            );
        }
        let no_dc = r#"{"session":{"type":"skydive"},"transport":{"type":"webrtc","sdp":"v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 106\r\n"}}"#;
        assert!(SignalRequest::parse(no_dc.as_bytes()).is_err());
        let blank_sdp =
            r#"{"session":{"type":"skydive"},"transport":{"type":"webrtc","sdp":"  "}}"#;
        assert!(SignalRequest::parse(blank_sdp.as_bytes()).is_err());
        let duplicate = r#"{"session":{"type":"skydive","type":"skydive"},"transport":{"type":"webrtc","sdp":"v=0"}}"#;
        assert!(SignalRequest::parse(duplicate.as_bytes()).is_err());
    }

    #[test]
    fn test_parse_instruction_event_validation() {
        let valid = br#"{"type":"input.text.append","event_id":"e1","submission_id":"s1","source":"typed","text":"Click the red square."}"#;
        let event = parse_client_event(valid, false).unwrap();
        assert_eq!(
            event,
            ClientEvent::InputTextAppend {
                event_id: "e1".into(),
                text: "Click the red square.".into(),
                submission_id: Some("s1".into())
            }
        );
        let without_submission =
            br#"{"type":"input.text.append","event_id":"e1","source":"typed","text":"hi"}"#;
        assert!(parse_client_event(without_submission, false).is_ok());

        for invalid in [
            r#"{"type":"input.text.append","event_id":"e1","source":"typed","text":"   "}"#.to_string(),
            format!(
                r#"{{"type":"input.text.append","event_id":"e1","source":"typed","text":"{}"}}"#,
                "a".repeat(MAX_INSTRUCTION_UTF16 + 1)
            ),
            // UTF-16 length counts a non-BMP char twice: 4097 emoji = 8194 units.
            format!(
                r#"{{"type":"input.text.append","event_id":"e1","source":"typed","text":"{}"}}"#,
                "😀".repeat(4097)
            ),
            r#"{"type":"input.text.append","event_id":"e1","source":"voice","text":"hi"}"#.into(),
            r#"{"type":"input.text.append","event_id":"e1","source":"typed","text":"hi","submission_id":""}"#.into(),
            r#"{"type":"input.text.append","event_id":"","source":"typed","text":"hi"}"#.into(),
            r#"{"type":"input.text.append","event_id":"e1","source":"typed","text":"hi","text":"other"}"#.into(),
        ] {
            assert!(
                parse_client_event(invalid.as_bytes(), false).is_err(),
                "must reject {invalid}"
            );
        }
        let valid_text = format!(
            r#"{{"type":"input.text.append","event_id":"e1","source":"typed","text":"{}"}}"#,
            "😀".repeat(4096)
        );
        assert!(parse_client_event(valid_text.as_bytes(), false).is_ok());
        assert!(parse_client_event(valid, true).is_err());
        assert!(parse_client_event(&vec![b' '; MAX_EVENT_BYTES + 1], false).is_err());
    }

    #[test]
    fn test_parse_command_results_validation() {
        let valid = br#"{"type":"computer.command.results","event_id":"e2","held_modifiers":[],"results":[{"command_id":"c1","status":"succeeded","timestamp":123.5},{"command_id":"c2","status":"skipped","code":"stale_context"},{"command_id":"c3","status":"failed","code":"invalid_command"}]}"#;
        let event = parse_client_event(valid, false).unwrap();
        let ClientEvent::ComputerCommandResults { results, .. } = event else {
            panic!("expected results event");
        };
        assert_eq!(results.len(), 3);
        assert_eq!(results[0].status, CommandResultStatus::Succeeded);
        assert_eq!(results[0].timestamp, Some(123.5));
        assert_eq!(results[1].code.as_deref(), Some("stale_context"));
        assert_eq!(results[2].status, CommandResultStatus::Failed);

        for invalid in [
            r#"{"type":"computer.command.results","event_id":"e2","results":[]}"#,
            r#"{"type":"computer.command.results","event_id":"e2","held_modifiers":["shift"],"results":[{"command_id":"c1","status":"succeeded"}]}"#,
            r#"{"type":"computer.command.results","event_id":"e2","results":[{"command_id":"c1","status":"failed","timestamp":1}]}"#,
            r#"{"type":"computer.command.results","event_id":"e2","results":[{"command_id":"c1","status":"skipped","timestamp":null}]}"#,
            r#"{"type":"computer.command.results","event_id":"e2","results":[{"command_id":"c1","status":"bogus"}]}"#,
            r#"{"type":"computer.command.results","event_id":"e2","results":[{"command_id":"","status":"succeeded"}]}"#,
            r#"{"type":"computer.command.results","event_id":"e2","results":[{"command_id":"c1","status":"succeeded","code":3}]}"#,
        ] {
            assert!(
                parse_client_event(invalid.as_bytes(), false).is_err(),
                "must reject {invalid}"
            );
        }
    }

    #[test]
    fn test_parse_other_client_events_and_roundtrip_results() {
        let close = br#"{"type":"session.close","event_id":"e9"}"#;
        assert_eq!(
            parse_client_event(close, false).unwrap(),
            ClientEvent::SessionClose {
                event_id: "e9".into()
            }
        );
        let telemetry =
            br#"{"type":"telemetry.report","event_id":"e3","records":[{"type":"startup"}]}"#;
        assert_eq!(
            parse_client_event(telemetry, false).unwrap(),
            ClientEvent::TelemetryReport {
                event_id: "e3".into(),
                record_count: 1
            }
        );
        let tool = br#"{"type":"tool.result.submit","event_id":"e4","call_id":"t1","status":"failed","output":"no tools"}"#;
        assert!(matches!(
            parse_client_event(tool, false).unwrap(),
            ClientEvent::ToolResultSubmit { .. }
        ));
        let bad_tool = br#"{"type":"tool.result.submit","event_id":"e4","call_id":"t1","status":"succeeded","output":"no"}"#;
        assert!(parse_client_event(bad_tool, false).is_err());
        for unknown in [
            r#"{"type":"unknown","event_id":"e1"}"#,
            r#"{"type":"computer.commands","event_id":"e1"}"#,
            r#"{"event_id":"e1"}"#,
        ] {
            assert!(parse_client_event(unknown.as_bytes(), false).is_err());
        }

        let result = CommandResult {
            command_id: "c1".into(),
            status: CommandResultStatus::Succeeded,
            code: None,
            timestamp: Some(12.25),
        };
        let text = computer_results_json("e5", &[result]);
        let decoded = parse_client_event(text.as_bytes(), false).unwrap();
        let ClientEvent::ComputerCommandResults { results, .. } = decoded else {
            panic!("expected results event");
        };
        assert_eq!(results[0].timestamp, Some(12.25));
    }

    #[test]
    fn test_command_stream_accepts_valid_begin_delta_ready_and_inherits_frame() {
        let mut stream = CommandStream::new();
        let updates = [
            begin("c1", "computer.label", Some(100)),
            CommandUpdate::delta_text("c1", "hel", Some(100)),
            CommandUpdate::delta_text("c1", "lo", None),
            ready("c1", "computer.label", None),
        ];
        let validated = stream.apply_outbound_batch(42, &updates).unwrap();
        assert_eq!(validated.len(), 4);
        match &validated[3] {
            ValidatedUpdate::Ready {
                command_type,
                effective_capture_ms,
                capture_ms,
                ..
            } => {
                assert_eq!(command_type, "computer.label");
                assert_eq!(*effective_capture_ms, Some(100));
                assert_eq!(*capture_ms, None);
            }
            other => panic!("expected ready, got {other:?}"),
        }
        assert_eq!(stream.last_batch_seq(), Some(42));
        assert!(stream.is_completed("c1"));
        let json = validated[3].to_json();
        assert_eq!(json["op"], "ready");
        assert!(json.get("input_video_capture_ntp_ms").is_none());
        let event_json = computer_commands_json(42, &validated);
        let event: Value = serde_json::from_str(&event_json).unwrap();
        assert_eq!(event["type"], "computer.commands");
        assert_eq!(event["batch_seq"], 42);
        assert_eq!(event["updates"].as_array().unwrap().len(), 4);
    }

    #[test]
    fn test_command_stream_sequence_limits_and_atomicity() {
        let mut stream = CommandStream::new();
        stream.apply_outbound_batch(10, &[]).unwrap();
        let snapshot = stream.clone();
        assert_eq!(stream.last_batch_seq(), Some(10));
        // Wrong next sequence leaves state untouched.
        assert!(stream
            .apply_outbound_batch(12, &[begin("c1", "computer.label", Some(1))])
            .is_err());
        assert_eq!(stream.last_batch_seq(), snapshot.last_batch_seq());
        assert_eq!(stream.pending_count(), 0);

        // A failing update later in the batch rolls back earlier updates.
        assert!(stream
            .apply_outbound_batch(
                11,
                &[
                    begin("c1", "computer.label", Some(1)),
                    ready("c1", "computer.label", None),
                    ready("c2", "computer.label", None)
                ]
            )
            .is_err());
        assert_eq!(stream.last_batch_seq(), Some(10));
        assert_eq!(stream.pending_count(), 0);
        assert!(!stream.is_completed("c1"));

        // First sequence can be any nonnegative integer.
        let mut fresh = CommandStream::new();
        fresh.apply_outbound_batch(u64::MAX - 1, &[]).unwrap();
        fresh.apply_outbound_batch(u64::MAX, &[]).unwrap();
        assert!(fresh.apply_outbound_batch(0, &[]).is_err());

        let too_many: Vec<_> = (0..MAX_UPDATES_PER_BATCH + 1)
            .map(|i| CommandUpdate::cancelled(format!("c{i}"), None))
            .collect();
        assert!(fresh.apply_outbound_batch(0, &too_many).is_err());
    }

    #[test]
    fn test_command_stream_preview_rules_and_completed_ids() {
        let stamp = Some(500);
        // Direct ready needs a frame reference unless terminal.
        let mut stream = CommandStream::new();
        assert!(stream
            .apply_outbound_batch(0, &[ready("c0", "computer.label", None)])
            .is_err());
        assert!(stream
            .apply_outbound_batch(0, &[ready("c0", "computer.sleep", None)])
            .is_err());
        let validated = stream
            .apply_outbound_batch(0, &[ready("c0", "computer.stop", None)])
            .unwrap();
        assert_eq!(validated.len(), 1);
        assert!(stream
            .apply_outbound_batch(1, &[ready("c0", "computer.stop", None)])
            .is_err());

        // Duplicate begin, delta without begin, and mismatched kinds all fail.
        let mut stream = CommandStream::new();
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.label", stamp),
                    begin("c1", "computer.label", stamp)
                ]
            )
            .is_err());
        assert!(stream
            .apply_outbound_batch(0, &[CommandUpdate::delta_text("c1", "x", stamp)])
            .is_err());
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.label", stamp),
                    ready("c1", "computer.move", stamp)
                ]
            )
            .is_err());
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.click", stamp),
                    CommandUpdate::delta_text("c1", "x", stamp)
                ]
            )
            .is_err());
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.label", stamp),
                    ready("c1", "computer.click", stamp)
                ]
            )
            .is_err());

        // Text preview limit and ink point preview limit are enforced.
        let long = "a".repeat(MAX_PREVIEW_TEXT_UTF16 + 1);
        let mut stream = CommandStream::new();
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.label", stamp),
                    CommandUpdate::delta_text("c1", long, stamp)
                ]
            )
            .is_err());
        let mut stream = CommandStream::new();
        let points: Vec<String> = (0..=MAX_PREVIEW_INK_POINTS)
            .map(|i| format!("{i},0"))
            .collect();
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.ink", stamp),
                    CommandUpdate::delta_points("c1", points, stamp)
                ]
            )
            .is_err());
        let mut stream = CommandStream::new();
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.label", stamp),
                    CommandUpdate::delta_points("c1", vec!["1,2".into()], stamp)
                ]
            )
            .is_err());
        // Unknown preview kind allows text deltas until ready decides the type.
        let mut stream = CommandStream::new();
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "custom.kind", stamp),
                    CommandUpdate::delta_text("c1", "x", stamp)
                ]
            )
            .is_err());
        let mut stream = CommandStream::new();
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    CommandUpdate::begin("c1", None, stamp),
                    CommandUpdate::delta_text("c1", "x", stamp),
                    ready("c1", "computer.label", stamp)
                ]
            )
            .is_ok());

        // Cancelling ends a stream and prevents reuse; cancel of unknown id is allowed.
        let mut stream = CommandStream::new();
        let validated = stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.text", stamp),
                    CommandUpdate::cancelled("c1", stamp),
                    CommandUpdate::cancelled("ghost", None),
                ],
            )
            .unwrap();
        assert_eq!(validated.len(), 3);
        assert!(stream.is_completed("c1"));
        assert!(stream.is_completed("ghost"));
        assert!(stream
            .apply_outbound_batch(1, &[begin("c1", "computer.text", stamp)])
            .is_err());
    }

    #[test]
    fn test_command_stream_frame_reference_validation() {
        for stamp in [Some(0), Some(MAX_CAPTURE_REFERENCE), Some(u64::MAX)] {
            let mut stream = CommandStream::new();
            assert!(stream
                .apply_outbound_batch(0, &[begin("c1", "computer.label", stamp)])
                .is_err());
        }
        let mut stream = CommandStream::new();
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    CommandUpdate::begin("c1", None, None),
                    ready("c1", "computer.label", None)
                ]
            )
            .is_err());
        // Terminal ready may omit a frame reference even with a begin.
        assert!(stream
            .apply_outbound_batch(
                0,
                &[
                    begin("c1", "computer.stop", None),
                    ready("c1", "computer.stop", None)
                ]
            )
            .is_ok());
    }

    #[test]
    fn test_command_stream_safety_gating() {
        let mut stream = CommandStream::new();
        stream.begin_safety("check-1").unwrap();
        assert!(stream.is_safety_active());
        assert!(stream.begin_safety("check-2").is_err());
        assert!(stream
            .apply_outbound_batch(0, &[ready("c1", "computer.stop", None)])
            .is_err());
        assert!(stream.finish_safety("check-1", "denied").is_err());
        assert!(stream.finish_safety("check-2", "allowed").is_err());
        assert!(stream.finish_safety("check-1", "allowed").is_ok());
        assert!(!stream.is_safety_active());
        assert!(stream
            .apply_outbound_batch(0, &[ready("c1", "computer.stop", None)])
            .is_ok());
        assert!(stream.finish_safety("check-1", "allowed").is_err());
    }

    #[test]
    fn test_outbound_event_shapes() {
        let created: Value = serde_json::from_str(&session_created_json("sess-1", 7)).unwrap();
        assert_eq!(created["type"], "session.created");
        assert_eq!(created["session"]["id"], "sess-1");
        assert_eq!(created["session"]["state_revision"], 7);

        let accepted: Value = serde_json::from_str(&input_accepted_json("e1", Some("s1"))).unwrap();
        assert_eq!(accepted["type"], "input.accepted");
        assert_eq!(accepted["delivery"], "inference_transport");
        assert_eq!(accepted["client_event_id"], "e1");
        assert_eq!(accepted["submission_id"], "s1");
        let accepted_without: Value =
            serde_json::from_str(&input_accepted_json("e1", None)).unwrap();
        assert!(accepted_without.get("submission_id").is_none());

        let closed: Value =
            serde_json::from_str(&session_closed_json(CloseReason::ClientClosed)).unwrap();
        assert_eq!(closed["type"], "session.closed");
        assert_eq!(closed["reason"], "client_closed");

        let err: Value = serde_json::from_str(&gateway_error_json(
            "protocol_error",
            "bad event",
            Some("e1"),
        ))
        .unwrap();
        assert_eq!(err["type"], "error");
        assert_eq!(err["error"]["code"], "protocol_error");
        assert_eq!(err["error"]["client_event_id"], "e1");

        let started: Value = serde_json::from_str(&safety_started_json("check-1")).unwrap();
        assert_eq!(started["type"], "computer.safety.started");
        assert_eq!(started["check_id"], "check-1");
        let finished: Value =
            serde_json::from_str(&safety_finished_json("check-1", "allowed")).unwrap();
        assert_eq!(finished["type"], "computer.safety.finished");
        assert_eq!(finished["outcome"], "allowed");
    }
}
