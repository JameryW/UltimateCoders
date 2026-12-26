//! Transport-independent realtime session state machine.
//!
//! [`SessionCore`] owns the Skydive session contract: phase transitions,
//! receipts, command batches, command result tracking, safety checks, frame
//! context invalidation and protocol-error shutdown. The WebRTC runtime in
//! [`crate::webrtc`] only feeds it channel/media events and enqueues the
//! returned outbound JSON lines.

use std::collections::HashSet;
use std::sync::Arc;

use serde::Serialize;

use crate::agent::{
    AgentDirective, CommandAgent, FrameContext, InstructionContext, ResultContext,
    VideoFrameContext,
};
use crate::frame_timing::{FrameIndex, FrameTiming};
pub use crate::protocol::CloseReason;
use crate::protocol::{
    computer_commands_json, gateway_error_json, input_accepted_json, parse_client_event,
    safety_finished_json, safety_started_json, session_closed_json, session_created_json,
    validate_identifier, ClientEvent, CommandResultStatus, CommandStream, CommandUpdate,
    ProtocolError, ValidatedUpdate, MAX_UPDATES_PER_BATCH,
};

/// Lifecycle phase of one realtime session.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SessionPhase {
    AwaitingChannel,
    Active,
    Closed,
}

impl SessionPhase {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::AwaitingChannel => "awaiting_channel",
            Self::Active => "active",
            Self::Closed => "closed",
        }
    }
}

/// Outbound work produced by one core transition.
#[derive(Debug, Clone, Default)]
pub struct CoreActions {
    /// Ordered JSON text events to enqueue on the data channel.
    pub outbound: Vec<String>,
    /// When present, the transport should drain the outbound queue briefly and
    /// then close the peer connection and remove the session.
    pub close: Option<CloseReason>,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
pub struct SessionStats {
    pub instructions_received: u64,
    pub results_received: u64,
    pub results_succeeded: u64,
    pub results_failed: u64,
    pub results_skipped: u64,
    pub frames_received: u64,
    pub commands_issued: u64,
    pub commands_cancelled: u64,
    pub telemetry_reports: u64,
    pub safety_checks_started: u64,
    pub safety_checks_finished: u64,
    pub protocol_errors: u64,
}

/// Read-only session state used by status endpoints and tests.
#[derive(Debug, Clone)]
pub struct CoreSnapshot {
    pub id: String,
    pub phase: SessionPhase,
    pub state_revision: u64,
    pub instruction_version: u64,
    pub safety_active: bool,
    pub safety_check_id: Option<String>,
    pub batch_seq_next: u64,
    pub last_batch_seq: Option<u64>,
    pub pending_results: usize,
    pub close_reason: Option<CloseReason>,
    pub stats: SessionStats,
}

/// One realtime session's protocol state.
#[derive(Debug)]
pub struct SessionCore {
    id: String,
    phase: SessionPhase,
    state_revision: u64,
    instruction_version: u64,
    command_stream: CommandStream,
    next_batch_seq: u64,
    ready_commands: HashSet<String>,
    safety_check: Option<String>,
    close_reason: Option<CloseReason>,
    stats: SessionStats,
}

impl SessionCore {
    pub fn new(id: impl Into<String>) -> Self {
        Self {
            id: id.into(),
            phase: SessionPhase::AwaitingChannel,
            state_revision: 0,
            instruction_version: 0,
            command_stream: CommandStream::new(),
            next_batch_seq: 0,
            ready_commands: HashSet::new(),
            safety_check: None,
            close_reason: None,
            stats: SessionStats::default(),
        }
    }

    pub fn id(&self) -> &str {
        &self.id
    }

    pub fn phase(&self) -> SessionPhase {
        self.phase
    }

    pub fn close_reason(&self) -> Option<CloseReason> {
        self.close_reason
    }

    pub fn snapshot(&self) -> CoreSnapshot {
        CoreSnapshot {
            id: self.id.clone(),
            phase: self.phase,
            state_revision: self.state_revision,
            instruction_version: self.instruction_version,
            safety_active: self.safety_check.is_some(),
            safety_check_id: self.safety_check.clone(),
            batch_seq_next: self.next_batch_seq,
            last_batch_seq: self.command_stream.last_batch_seq(),
            pending_results: self.ready_commands.len(),
            close_reason: self.close_reason,
            stats: self.stats,
        }
    }

    /// Handle the ordered data channel opening. Emits `session.created` once.
    pub fn on_channel_open(&mut self) -> CoreActions {
        if self.phase != SessionPhase::AwaitingChannel {
            return CoreActions::default();
        }
        self.phase = SessionPhase::Active;
        CoreActions {
            outbound: vec![session_created_json(&self.id, self.state_revision)],
            close: None,
        }
    }

    /// Handle one inbound data-channel message.
    pub fn on_client_message(
        &mut self,
        bytes: &[u8],
        binary: bool,
        frames: &FrameIndex,
        agent: &dyn CommandAgent,
    ) -> CoreActions {
        if self.phase != SessionPhase::Active {
            return CoreActions::default();
        }
        let event = match parse_client_event(bytes, binary) {
            Ok(event) => event,
            Err(error) => return self.protocol_error(None, &error.to_string(), Vec::new()),
        };

        let event_id = event.event_id().to_owned();
        let mut outbound = Vec::new();
        let mut directives = Vec::new();

        match event {
            ClientEvent::InputTextAppend {
                text,
                submission_id,
                ..
            } => {
                if let Err(error) = self.cancel_streaming_previews(&mut outbound) {
                    return self.protocol_error(Some(&event_id), &error.to_string(), outbound);
                }
                let Some(next_version) = self.instruction_version.checked_add(1) else {
                    return self.protocol_error(
                        Some(&event_id),
                        "instruction version overflow",
                        outbound,
                    );
                };
                self.instruction_version = next_version;
                self.stats.instructions_received =
                    self.stats.instructions_received.saturating_add(1);
                frames.invalidate();
                outbound.push(input_accepted_json(&event_id, submission_id.as_deref()));

                let context = InstructionContext {
                    session_id: self.id.clone(),
                    instruction_version: self.instruction_version,
                    frame_generation: frames.generation(),
                    text,
                };
                directives = agent.on_instruction(&context);
            }
            ClientEvent::ComputerCommandResults { results, .. } => {
                let mut seen: HashSet<&str> = HashSet::new();
                for result in &results {
                    if !seen.insert(result.command_id.as_str()) {
                        return self.protocol_error(
                            Some(&event_id),
                            "duplicate command result",
                            outbound,
                        );
                    }
                    if !self.ready_commands.contains(&result.command_id) {
                        return self.protocol_error(
                            Some(&event_id),
                            "result for unknown or unready command",
                            outbound,
                        );
                    }
                }

                for result in results {
                    self.ready_commands.remove(&result.command_id);
                    self.stats.results_received = self.stats.results_received.saturating_add(1);
                    match result.status {
                        CommandResultStatus::Succeeded => {
                            self.stats.results_succeeded =
                                self.stats.results_succeeded.saturating_add(1);
                        }
                        CommandResultStatus::Failed => {
                            self.stats.results_failed = self.stats.results_failed.saturating_add(1);
                        }
                        CommandResultStatus::Skipped => {
                            self.stats.results_skipped =
                                self.stats.results_skipped.saturating_add(1);
                        }
                    }
                    let context = ResultContext {
                        session_id: self.id.clone(),
                        instruction_version: self.instruction_version,
                        command_id: result.command_id,
                        status: result.status,
                        code: result.code,
                    };
                    directives.extend(agent.on_result(&context));
                }
            }
            ClientEvent::ToolResultSubmit { .. } => {
                return self.protocol_error(Some(&event_id), "unknown tool call", outbound);
            }
            ClientEvent::SessionClose { .. } => {
                self.phase = SessionPhase::Closed;
                self.close_reason = Some(CloseReason::ClientClosed);
                self.safety_check = None;
                frames.invalidate();
                outbound.push(session_closed_json(CloseReason::ClientClosed));
                return CoreActions {
                    outbound,
                    close: Some(CloseReason::ClientClosed),
                };
            }
            ClientEvent::TelemetryReport { .. } => {
                self.stats.telemetry_reports = self.stats.telemetry_reports.saturating_add(1);
            }
        }

        if let Err(error) = self.apply_directives(&directives, &mut outbound) {
            return self.protocol_error(Some(&event_id), &error.to_string(), outbound);
        }
        CoreActions {
            outbound,
            close: None,
        }
    }

    /// Feed a decoded STIME timing record into the bounded frame index.
    /// Ignored frames (duplicates, stale, invalid) produce no events.
    pub fn on_timing_stamp(
        &mut self,
        timing: FrameTiming,
        frames: &FrameIndex,
        agent: &dyn CommandAgent,
    ) -> CoreActions {
        self.handle_frame_timing(timing, None, frames, agent)
    }

    /// Feed a STIME timing record together with the complete Annex-B H.264
    /// access unit it belongs to. Metadata-only agents see `on_frame`; vision
    /// agents additionally see `on_video_frame` with the reconstructed unit.
    pub fn on_video_access_unit(
        &mut self,
        timing: FrameTiming,
        h264_annexb: Arc<[u8]>,
        frames: &FrameIndex,
        agent: &dyn CommandAgent,
    ) -> CoreActions {
        self.handle_frame_timing(timing, Some(h264_annexb), frames, agent)
    }

    fn handle_frame_timing(
        &mut self,
        timing: FrameTiming,
        h264_annexb: Option<Arc<[u8]>>,
        frames: &FrameIndex,
        agent: &dyn CommandAgent,
    ) -> CoreActions {
        if self.phase == SessionPhase::Closed {
            return CoreActions::default();
        }
        let Some(stamp) = frames.record(timing) else {
            return CoreActions::default();
        };
        self.stats.frames_received = self.stats.frames_received.saturating_add(1);
        if self.phase != SessionPhase::Active || self.safety_check.is_some() {
            // Safety checks suspend command generation. A pending agent
            // instruction remains pending until a later post-safety frame.
            return CoreActions::default();
        }

        let context = FrameContext {
            session_id: self.id.clone(),
            instruction_version: self.instruction_version,
            frame: stamp,
        };
        let mut directives = agent.on_frame(&context);
        if let Some(h264_annexb) = h264_annexb.filter(|bytes| !bytes.is_empty()) {
            let context = VideoFrameContext {
                session_id: self.id.clone(),
                instruction_version: self.instruction_version,
                frame: stamp,
                h264_annexb,
            };
            directives.extend(agent.on_video_frame(&context));
        }
        let mut outbound = Vec::new();
        if let Err(error) = self.apply_directives(&directives, &mut outbound) {
            return self.protocol_error(None, &error.to_string(), outbound);
        }
        CoreActions {
            outbound,
            close: None,
        }
    }

    /// Apply directives drained asynchronously by the gateway's agent poller.
    /// Late output that races with a safety check is dropped rather than
    /// failing the session; all other validation remains fail-closed.
    pub fn apply_agent_directives(&mut self, directives: Vec<AgentDirective>) -> CoreActions {
        if self.phase != SessionPhase::Active
            || self.safety_check.is_some()
            || directives.is_empty()
        {
            return CoreActions::default();
        }
        let mut outbound = Vec::new();
        if let Err(error) = self.apply_directives(&directives, &mut outbound) {
            return self.protocol_error(None, &error.to_string(), outbound);
        }
        CoreActions {
            outbound,
            close: None,
        }
    }

    /// Begin a safety check from the session/operator side.
    pub fn start_safety_check(&mut self, check_id: &str) -> CoreActions {
        if self.phase != SessionPhase::Active {
            return CoreActions::default();
        }
        let mut outbound = Vec::new();
        match self.emit_begin_safety(check_id, &mut outbound) {
            Ok(()) => CoreActions {
                outbound,
                close: None,
            },
            Err(error) => self.protocol_error(None, &error.to_string(), outbound),
        }
    }

    /// Finish the active safety check. Only `allowed` resumes commands.
    pub fn finish_safety_check(&mut self, check_id: &str, outcome: &str) -> CoreActions {
        if self.phase != SessionPhase::Active {
            return CoreActions::default();
        }
        let mut outbound = Vec::new();
        match self.emit_finish_safety(check_id, outcome, &mut outbound) {
            Ok(()) => CoreActions {
                outbound,
                close: None,
            },
            Err(error) => self.protocol_error(None, &error.to_string(), outbound),
        }
    }

    /// Close the session from the gateway side.
    pub fn force_close(&mut self, reason: CloseReason) -> CoreActions {
        if self.phase == SessionPhase::Closed {
            return CoreActions::default();
        }
        let was_active = self.phase == SessionPhase::Active;
        self.phase = SessionPhase::Closed;
        self.close_reason = Some(reason);
        self.safety_check = None;
        let outbound = if was_active {
            vec![session_closed_json(reason)]
        } else {
            Vec::new()
        };
        CoreActions {
            outbound,
            close: Some(reason),
        }
    }

    /// Mark the session closed because the transport disappeared. No wire
    /// event is emitted; callers use this only after the channel/PC is gone.
    pub fn on_transport_closed(&mut self, reason: CloseReason) {
        self.phase = SessionPhase::Closed;
        if self.close_reason.is_none() {
            self.close_reason = Some(reason);
        }
        self.safety_check = None;
    }

    fn apply_directives(
        &mut self,
        directives: &[AgentDirective],
        outbound: &mut Vec<String>,
    ) -> Result<(), ProtocolError> {
        for directive in directives {
            match directive {
                AgentDirective::CommandUpdates(updates) => {
                    if self.safety_check.is_some() {
                        return Err(ProtocolError::new("commands during safety check"));
                    }
                    self.emit_command_updates(updates.clone(), outbound)?;
                }
                AgentDirective::BeginSafety { check_id } => {
                    self.emit_begin_safety(check_id, outbound)?;
                }
                AgentDirective::FinishSafety { check_id, outcome } => {
                    self.emit_finish_safety(check_id, outcome, outbound)?;
                }
            }
        }
        Ok(())
    }

    fn emit_command_updates(
        &mut self,
        updates: Vec<CommandUpdate>,
        outbound: &mut Vec<String>,
    ) -> Result<(), ProtocolError> {
        if updates.is_empty() {
            return Ok(());
        }
        let mut draft_stream = self.command_stream.clone();
        let mut next_batch_seq = self.next_batch_seq;
        let mut ready_to_insert: Vec<String> = Vec::new();
        let mut issued_add = 0u64;
        let mut cancelled_add = 0u64;
        let mut pending_outbound = Vec::new();

        for chunk in updates.chunks(MAX_UPDATES_PER_BATCH) {
            let batch_seq = next_batch_seq;
            let validated = draft_stream.apply_outbound_batch(batch_seq, chunk)?;
            next_batch_seq = batch_seq
                .checked_add(1)
                .ok_or_else(|| ProtocolError::new("command batch sequence overflow"))?;
            for update in &validated {
                match update {
                    ValidatedUpdate::Ready { command_id, .. } => {
                        issued_add = issued_add.saturating_add(1);
                        ready_to_insert.push(command_id.clone());
                    }
                    ValidatedUpdate::Cancelled { .. } => {
                        cancelled_add = cancelled_add.saturating_add(1);
                    }
                    _ => {}
                }
            }
            pending_outbound.push(computer_commands_json(batch_seq, &validated));
        }

        // Commit only after every chunk validated.
        self.command_stream = draft_stream;
        self.next_batch_seq = next_batch_seq;
        self.stats.commands_issued = self.stats.commands_issued.saturating_add(issued_add);
        self.stats.commands_cancelled = self.stats.commands_cancelled.saturating_add(cancelled_add);
        for command_id in ready_to_insert {
            self.ready_commands.insert(command_id);
        }
        outbound.extend(pending_outbound);
        Ok(())
    }

    fn cancel_streaming_previews(
        &mut self,
        outbound: &mut Vec<String>,
    ) -> Result<(), ProtocolError> {
        let pending = self.command_stream.pending_command_ids();
        if pending.is_empty() {
            return Ok(());
        }
        let updates = pending
            .into_iter()
            .map(|command_id| CommandUpdate::cancelled(command_id, None))
            .collect();
        self.emit_command_updates(updates, outbound)
    }

    fn emit_begin_safety(
        &mut self,
        check_id: &str,
        outbound: &mut Vec<String>,
    ) -> Result<(), ProtocolError> {
        validate_identifier(check_id)?;
        if self.safety_check.is_some() {
            return Err(ProtocolError::new("overlapping safety checks"));
        }
        // Cancel unfinished previews before suspending command output.
        self.cancel_streaming_previews(outbound)?;
        self.command_stream.begin_safety(check_id)?;
        self.safety_check = Some(check_id.to_owned());
        self.stats.safety_checks_started = self.stats.safety_checks_started.saturating_add(1);
        outbound.push(safety_started_json(check_id));
        Ok(())
    }

    fn emit_finish_safety(
        &mut self,
        check_id: &str,
        outcome: &str,
        outbound: &mut Vec<String>,
    ) -> Result<(), ProtocolError> {
        validate_identifier(check_id)?;
        if self.safety_check.as_deref() != Some(check_id) {
            return Err(ProtocolError::new("safety check mismatch"));
        }
        self.command_stream.finish_safety(check_id, outcome)?;
        self.safety_check = None;
        self.stats.safety_checks_finished = self.stats.safety_checks_finished.saturating_add(1);
        outbound.push(safety_finished_json(check_id, outcome));
        Ok(())
    }

    fn protocol_error(
        &mut self,
        client_event_id: Option<&str>,
        message: &str,
        mut outbound: Vec<String>,
    ) -> CoreActions {
        if self.phase == SessionPhase::Closed {
            return CoreActions::default();
        }
        let was_active = self.phase == SessionPhase::Active;
        self.phase = SessionPhase::Closed;
        self.close_reason = Some(CloseReason::ProtocolError);
        self.safety_check = None;
        self.stats.protocol_errors = self.stats.protocol_errors.saturating_add(1);
        if was_active {
            outbound.push(gateway_error_json(
                "protocol_error",
                message,
                client_event_id,
            ));
            outbound.push(session_closed_json(CloseReason::ProtocolError));
        }
        CoreActions {
            outbound,
            close: Some(CloseReason::ProtocolError),
        }
    }
}

#[cfg(test)]
mod tests {
    use std::collections::VecDeque;
    use std::sync::Mutex;

    use serde_json::{json, Value};

    use super::*;
    use crate::agent::{AgentDirective, LoopbackAgent};
    use crate::frame_timing::FrameTiming;

    fn active_core() -> (SessionCore, FrameIndex) {
        let frames = FrameIndex::new();
        let mut core = SessionCore::new("sess-1");
        let actions = core.on_channel_open();
        assert_eq!(actions.outbound.len(), 1);
        let created: Value = serde_json::from_str(&actions.outbound[0]).unwrap();
        assert_eq!(created["type"], "session.created");
        assert_eq!(created["session"]["id"], "sess-1");
        assert_eq!(core.phase(), SessionPhase::Active);
        (core, frames)
    }

    fn send(
        core: &mut SessionCore,
        frames: &FrameIndex,
        agent: &dyn CommandAgent,
        event: Value,
    ) -> CoreActions {
        core.on_client_message(event.to_string().as_bytes(), false, frames, agent)
    }

    fn send_text(
        core: &mut SessionCore,
        frames: &FrameIndex,
        agent: &dyn CommandAgent,
        text: &str,
        id: &str,
    ) -> CoreActions {
        send(
            core,
            frames,
            agent,
            json!({
                "type": "input.text.append",
                "event_id": id,
                "submission_id": "sub-1",
                "source": "typed",
                "text": text
            }),
        )
    }

    fn json_events(actions: &CoreActions) -> Vec<Value> {
        actions
            .outbound
            .iter()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect()
    }

    #[derive(Default)]
    struct QueueAgent {
        instructions: Mutex<VecDeque<Vec<AgentDirective>>>,
        frames: Mutex<VecDeque<Vec<AgentDirective>>>,
        results: Mutex<VecDeque<Vec<AgentDirective>>>,
        frame_calls: Mutex<Vec<FrameContext>>,
    }

    impl CommandAgent for QueueAgent {
        fn on_instruction(&self, _context: &InstructionContext) -> Vec<AgentDirective> {
            self.instructions
                .lock()
                .unwrap()
                .pop_front()
                .unwrap_or_default()
        }

        fn on_frame(&self, context: &FrameContext) -> Vec<AgentDirective> {
            self.frame_calls.lock().unwrap().push(context.clone());
            self.frames.lock().unwrap().pop_front().unwrap_or_default()
        }

        fn on_result(&self, _context: &ResultContext) -> Vec<AgentDirective> {
            self.results.lock().unwrap().pop_front().unwrap_or_default()
        }
    }

    #[test]
    fn test_session_full_duplex_instruction_frame_command_result_flow() {
        let (mut core, frames) = active_core();
        let agent = LoopbackAgent::new();

        // Pre-instruction video produces no command.
        let actions = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 1_000,
                elapsed_us: 10,
            },
            &frames,
            &agent,
        );
        assert!(actions.outbound.is_empty());
        assert_eq!(frames.latest().unwrap().capture_ms, 1_000);

        let actions = send_text(&mut core, &frames, &agent, "click the red square", "e1");
        let events = json_events(&actions);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["type"], "input.accepted");
        assert_eq!(events[0]["delivery"], "inference_transport");
        assert_eq!(events[0]["client_event_id"], "e1");
        assert_eq!(events[0]["submission_id"], "sub-1");
        // New instruction invalidates earlier frame context.
        assert!(frames.latest().is_none());
        assert_eq!(frames.generation(), 1);
        assert_eq!(core.snapshot().instruction_version, 1);
        assert_eq!(core.snapshot().stats.instructions_received, 1);

        // Post-instruction frame triggers one frame-linked loopback command.
        let actions = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 1_050,
                elapsed_us: 20,
            },
            &frames,
            &agent,
        );
        let events = json_events(&actions);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["type"], "computer.commands");
        assert_eq!(events[0]["batch_seq"], 0);
        let updates = events[0]["updates"].as_array().unwrap();
        assert_eq!(updates.len(), 2);
        assert_eq!(updates[0]["op"], "begin");
        assert_eq!(updates[0]["command_id"], "loopback-1");
        assert_eq!(updates[0]["command_type"], "computer.label");
        assert_eq!(updates[0]["input_video_capture_ntp_ms"], 1_050);
        assert_eq!(updates[1]["op"], "ready");
        assert_eq!(updates[1]["command"]["type"], "computer.label");
        assert_eq!(
            updates[1]["command"]["text"],
            "Loopback: click the red square"
        );
        assert_eq!(updates[1]["input_video_capture_ntp_ms"], 1_050);
        let snapshot = core.snapshot();
        assert_eq!(snapshot.stats.commands_issued, 1);
        assert_eq!(snapshot.pending_results, 1);
        assert_eq!(snapshot.stats.frames_received, 2);

        // Another frame does not duplicate the command.
        let actions = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 1_100,
                elapsed_us: 30,
            },
            &frames,
            &agent,
        );
        assert!(actions.outbound.is_empty());

        // Command result completes the pending command and invokes the agent.
        let actions = send(
            &mut core,
            &frames,
            &agent,
            json!({
                "type": "computer.command.results",
                "event_id": "e2",
                "held_modifiers": [],
                "results": [{"command_id": "loopback-1", "status": "succeeded", "timestamp": 12.5}]
            }),
        );
        assert!(actions.outbound.is_empty());
        let snapshot = core.snapshot();
        assert_eq!(snapshot.stats.results_received, 1);
        assert_eq!(snapshot.stats.results_succeeded, 1);
        assert_eq!(snapshot.pending_results, 0);

        // Reusing the completed command id as a result is a protocol error.
        let actions = send(
            &mut core,
            &frames,
            &agent,
            json!({
                "type": "computer.command.results",
                "event_id": "e3",
                "results": [{"command_id": "loopback-1", "status": "succeeded"}]
            }),
        );
        let events = json_events(&actions);
        assert_eq!(events[0]["type"], "error");
        assert_eq!(events[0]["error"]["code"], "protocol_error");
        assert_eq!(events[0]["error"]["client_event_id"], "e3");
        assert_eq!(events[1]["type"], "session.closed");
        assert_eq!(events[1]["reason"], "protocol_error");
        assert_eq!(actions.close, Some(CloseReason::ProtocolError));
        assert_eq!(core.phase(), SessionPhase::Closed);
    }

    #[test]
    fn test_session_second_instruction_advances_batches_and_ignores_old_frames() {
        let (mut core, frames) = active_core();
        let agent = LoopbackAgent::new();
        core.on_timing_stamp(
            FrameTiming {
                capture_ms: 100,
                elapsed_us: 1,
            },
            &frames,
            &agent,
        );
        assert_eq!(
            json_events(&send_text(&mut core, &frames, &agent, "first", "e1")).len(),
            1
        );
        let first = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 110,
                elapsed_us: 2,
            },
            &frames,
            &agent,
        );
        assert_eq!(
            json_events(&first)[0]["updates"][0]["command_id"],
            "loopback-1"
        );

        // Second instruction supersedes pending loopback work.
        assert_eq!(
            json_events(&send_text(&mut core, &frames, &agent, "second", "e2")).len(),
            1
        );
        // A frame from the old generation passed directly to the agent yields nothing.
        let old_stamp = crate::frame_timing::FrameStamp {
            capture_ms: 105,
            elapsed_us: 1,
            generation: 0,
        };
        assert!(agent
            .on_frame(&FrameContext {
                session_id: "sess-1".into(),
                instruction_version: 2,
                frame: old_stamp,
            })
            .is_empty());
        let second = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 120,
                elapsed_us: 3,
            },
            &frames,
            &agent,
        );
        let events = json_events(&second);
        assert_eq!(events[0]["type"], "computer.commands");
        assert_eq!(events[0]["batch_seq"], 1);
        assert_eq!(events[0]["updates"][0]["command_id"], "loopback-2");
        assert_eq!(events[0]["updates"][0]["input_video_capture_ntp_ms"], 120);
        assert_eq!(core.snapshot().instruction_version, 2);
        assert_eq!(core.snapshot().pending_results, 2);
    }

    #[test]
    fn test_session_client_close_and_closed_session_ignores_messages() {
        let (mut core, frames) = active_core();
        let agent = LoopbackAgent::new();
        let actions = send(
            &mut core,
            &frames,
            &agent,
            json!({"type":"session.close","event_id":"e9"}),
        );
        let events = json_events(&actions);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["type"], "session.closed");
        assert_eq!(events[0]["reason"], "client_closed");
        assert_eq!(actions.close, Some(CloseReason::ClientClosed));
        assert_eq!(core.phase(), SessionPhase::Closed);

        let ignored = send(
            &mut core,
            &frames,
            &agent,
            json!({"type":"input.text.append","event_id":"e10","source":"typed","text":"late"}),
        );
        assert!(ignored.outbound.is_empty());
        assert!(ignored.close.is_none());
        assert!(send_text(&mut core, &frames, &agent, "late", "e11")
            .outbound
            .is_empty());
        let timing = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 10,
                elapsed_us: 1,
            },
            &frames,
            &agent,
        );
        assert!(timing.outbound.is_empty());
    }

    #[test]
    fn test_session_protocol_errors_are_bounded_and_terminate_session() {
        let cases: Vec<(&[u8], bool)> = vec![
            (b"not json", false),
            (br#"{"type":"unknown","event_id":"e1"}"#, false),
            (b"{}", true),
            (br#"{"type":"input.text.append","event_id":"e1","source":"typed","text":"a","text":"b"}"#, false),
            (br#"{"type":"session.close"}"#, false),
        ];
        for (bytes, binary) in cases {
            let (mut core, frames) = active_core();
            let agent = LoopbackAgent::new();
            let actions = core.on_client_message(bytes, binary, &frames, &agent);
            let events = json_events(&actions);
            assert_eq!(events.len(), 2, "case {:?}", String::from_utf8_lossy(bytes));
            assert_eq!(events[0]["type"], "error");
            assert_eq!(events[0]["error"]["code"], "protocol_error");
            assert_eq!(events[1]["type"], "session.closed");
            assert_eq!(events[1]["reason"], "protocol_error");
            assert_eq!(actions.close, Some(CloseReason::ProtocolError));
            assert_eq!(core.phase(), SessionPhase::Closed);
            assert_eq!(core.snapshot().stats.protocol_errors, 1);
        }
    }

    #[test]
    fn test_session_multiple_results_are_atomic_on_validation_error() {
        let (mut core, frames) = active_core();
        let agent = QueueAgent::default();
        // Directly enqueue a ready command via a scripted frame.
        agent
            .frames
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(vec![
                CommandUpdate::ready(
                    "c1",
                    "computer.stop",
                    json!({"type": "computer.stop"}),
                    None,
                ),
            ])]);
        let actions = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 10,
                elapsed_us: 1,
            },
            &frames,
            &agent,
        );
        assert_eq!(json_events(&actions).len(), 1);
        assert_eq!(core.snapshot().pending_results, 1);

        // Second result is unknown, so neither result may be consumed.
        let actions = send(
            &mut core,
            &frames,
            &agent,
            json!({
                "type": "computer.command.results",
                "event_id": "e2",
                "results": [
                    {"command_id": "c1", "status": "succeeded"},
                    {"command_id": "missing", "status": "failed", "code": "invalid_command"}
                ]
            }),
        );
        let events = json_events(&actions);
        assert_eq!(events[0]["type"], "error");
        assert_eq!(core.phase(), SessionPhase::Closed);
        // Validation happened before mutation.
        let snapshot = core.snapshot();
        assert_eq!(snapshot.stats.results_received, 0);
        assert_eq!(snapshot.pending_results, 1);
    }

    #[test]
    fn test_session_safety_check_cancels_previews_suspends_commands_and_resumes() {
        let (mut core, frames) = active_core();
        let agent = QueueAgent::default();
        agent
            .instructions
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(vec![
                CommandUpdate::begin("c1", Some("computer.label".into()), Some(100)),
            ])]);
        agent
            .frames
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(vec![
                CommandUpdate::ready(
                    "c2",
                    "computer.stop",
                    json!({"type": "computer.stop"}),
                    None,
                ),
            ])]);
        let actions = send_text(&mut core, &frames, &agent, "start", "e1");
        let events = json_events(&actions);
        assert_eq!(events.len(), 2);
        assert_eq!(events[0]["type"], "input.accepted");
        assert_eq!(events[1]["type"], "computer.commands");
        assert_eq!(events[1]["batch_seq"], 0);
        assert_eq!(events[1]["updates"][0]["op"], "begin");
        assert_eq!(core.snapshot().batch_seq_next, 1);

        // Starting safety cancels the unfinished preview before suspending.
        let actions = core.start_safety_check("check-1");
        let events = json_events(&actions);
        assert_eq!(events.len(), 2);
        assert_eq!(events[0]["type"], "computer.commands");
        assert_eq!(events[0]["batch_seq"], 1);
        assert_eq!(events[0]["updates"][0]["op"], "cancelled");
        assert_eq!(events[0]["updates"][0]["command_id"], "c1");
        assert_eq!(events[1]["type"], "computer.safety.started");
        assert_eq!(events[1]["check_id"], "check-1");
        let snapshot = core.snapshot();
        assert!(snapshot.safety_active);
        assert_eq!(snapshot.stats.commands_cancelled, 1);
        assert_eq!(snapshot.stats.safety_checks_started, 1);
        assert_eq!(snapshot.batch_seq_next, 2);

        // Overlapping checks fail closed.
        let overlap = core.start_safety_check("check-2");
        let overlap_events = json_events(&overlap);
        assert_eq!(overlap_events[0]["type"], "error");
        assert_eq!(overlap_events[1]["type"], "session.closed");
        assert_eq!(overlap.close, Some(CloseReason::ProtocolError));

        // Separate core to test suspension/resume.
        let (mut core, frames) = active_core();
        let agent = QueueAgent::default();
        let actions = core.start_safety_check("check-1");
        assert_eq!(json_events(&actions)[0]["type"], "computer.safety.started");
        agent
            .frames
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(vec![
                CommandUpdate::ready(
                    "c3",
                    "computer.stop",
                    json!({"type": "computer.stop"}),
                    None,
                ),
            ])]);
        let suspended = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 500,
                elapsed_us: 10,
            },
            &frames,
            &agent,
        );
        assert!(suspended.outbound.is_empty());
        assert!(agent.frame_calls.lock().unwrap().is_empty());
        assert_eq!(core.snapshot().stats.frames_received, 1);

        // Wrong check or denied outcome closes; use a fresh core for allowed.
        let wrong = core.finish_safety_check("other", "allowed");
        assert_eq!(wrong.close, Some(CloseReason::ProtocolError));

        let (mut core, frames) = active_core();
        let agent = QueueAgent::default();
        core.start_safety_check("check-1");
        let allowed = core.finish_safety_check("check-1", "allowed");
        let events = json_events(&allowed);
        assert_eq!(events.len(), 1);
        assert_eq!(events[0]["type"], "computer.safety.finished");
        assert_eq!(events[0]["outcome"], "allowed");
        assert!(!core.snapshot().safety_active);
        agent
            .frames
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(vec![
                CommandUpdate::ready(
                    "c3",
                    "computer.stop",
                    json!({"type": "computer.stop"}),
                    None,
                ),
            ])]);
        let resumed = core.on_timing_stamp(
            FrameTiming {
                capture_ms: 501,
                elapsed_us: 10,
            },
            &frames,
            &agent,
        );
        let events = json_events(&resumed);
        assert_eq!(events[0]["type"], "computer.commands");
        assert_eq!(events[0]["updates"][0]["command_id"], "c3");

        let (mut core, _) = active_core();
        core.start_safety_check("check-1");
        let denied = core.finish_safety_check("check-1", "denied");
        let events = json_events(&denied);
        assert_eq!(events[0]["type"], "error");
        assert_eq!(events[1]["reason"], "protocol_error");
        assert_eq!(denied.close, Some(CloseReason::ProtocolError));
    }

    #[test]
    fn test_session_agent_updates_during_safety_fail_closed() {
        let (mut core, frames) = active_core();
        core.start_safety_check("check-1");
        let agent = QueueAgent::default();
        agent
            .instructions
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(vec![
                CommandUpdate::ready(
                    "c1",
                    "computer.stop",
                    json!({"type": "computer.stop"}),
                    None,
                ),
            ])]);
        let actions = send_text(&mut core, &frames, &agent, "during safety", "e1");
        let events = json_events(&actions);
        assert_eq!(events[0]["type"], "input.accepted");
        assert_eq!(events[1]["type"], "error");
        assert_eq!(
            events[1]["error"]["message"],
            "commands during safety check"
        );
        assert_eq!(events[2]["type"], "session.closed");
        assert_eq!(actions.close, Some(CloseReason::ProtocolError));
    }

    #[test]
    fn test_session_cancel_previews_on_new_instruction_and_batch_chunking() {
        let (mut core, frames) = active_core();
        let agent = QueueAgent::default();
        agent
            .instructions
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(vec![
                CommandUpdate::begin("c1", Some("computer.text".into()), Some(50)),
            ])]);
        let first = send_text(&mut core, &frames, &agent, "one", "e1");
        assert_eq!(json_events(&first).len(), 2);
        assert_eq!(core.snapshot().stats.commands_issued, 0);
        assert_eq!(core.snapshot().batch_seq_next, 1);

        let second = send_text(&mut core, &frames, &agent, "two", "e2");
        let events = json_events(&second);
        assert_eq!(events.len(), 2);
        assert_eq!(events[0]["type"], "computer.commands");
        assert_eq!(events[0]["updates"][0]["op"], "cancelled");
        assert_eq!(events[1]["type"], "input.accepted");
        assert_eq!(events[1]["client_event_id"], "e2");
        assert_eq!(core.snapshot().pending_results, 0);
        assert_eq!(core.snapshot().batch_seq_next, 2);
    }

    #[test]
    fn test_session_large_agent_output_is_chunked_into_valid_batches() {
        let (mut core, frames) = active_core();
        let agent = QueueAgent::default();
        let updates: Vec<CommandUpdate> = (0..130)
            .map(|index| {
                let id = format!("c{index}");
                CommandUpdate::ready(
                    id.clone(),
                    "computer.stop",
                    json!({ "type": "computer.stop" }),
                    None,
                )
            })
            .collect();
        agent
            .instructions
            .lock()
            .unwrap()
            .push_back(vec![AgentDirective::CommandUpdates(updates)]);
        let actions = send_text(&mut core, &frames, &agent, "many", "e1");
        let events = json_events(&actions);
        assert_eq!(events.len(), 3);
        assert_eq!(events[0]["type"], "input.accepted");
        assert_eq!(events[1]["type"], "computer.commands");
        assert_eq!(events[1]["batch_seq"], 0);
        assert_eq!(events[1]["updates"].as_array().unwrap().len(), 128);
        assert_eq!(events[2]["type"], "computer.commands");
        assert_eq!(events[2]["batch_seq"], 1);
        assert_eq!(events[2]["updates"].as_array().unwrap().len(), 2);
        assert_eq!(core.snapshot().stats.commands_issued, 130);
        assert_eq!(core.snapshot().pending_results, 130);
    }
}
