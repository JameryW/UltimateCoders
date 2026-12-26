//! Pluggable command agent boundary for realtime sessions.
//!
//! A [`CommandAgent`] observes accepted instructions, post-instruction frame
//! timestamps and command results. It returns [`AgentDirective`] values that
//! the session core validates and turns into peer-to-client data-channel
//! events. The built-in [`LoopbackAgent`] is a deterministic demo/test backend;
//! production deployments can plug an inference orchestrator behind the same
//! trait without touching WebRTC signaling or media transport.

use std::sync::{Arc, Mutex};

use serde_json::json;

use crate::frame_timing::FrameStamp;
use crate::protocol::{CommandResultStatus, CommandUpdate, MAX_INSTRUCTION_UTF16};

/// Context for a newly accepted typed instruction.
#[derive(Debug, Clone)]
pub struct InstructionContext {
    pub session_id: String,
    pub instruction_version: u64,
    /// Frame context generation after invalidation. Only frames recorded with
    /// this generation may be referenced by commands for this instruction.
    pub frame_generation: u64,
    pub text: String,
}

/// Context for a video frame carrying a STIME timing record.
#[derive(Debug, Clone)]
pub struct FrameContext {
    pub session_id: String,
    pub instruction_version: u64,
    pub frame: FrameStamp,
}

/// Context for a complete video access unit reconstructed from H.264 RTP.
///
/// The bytes are Annex-B NAL units (parameter sets, SEI and pictures) and are
/// only provided to agents that need pixel access; metadata-only agents keep
/// using [`CommandAgent::on_frame`].
#[derive(Debug, Clone)]
pub struct VideoFrameContext {
    pub session_id: String,
    pub instruction_version: u64,
    pub frame: FrameStamp,
    pub h264_annexb: Arc<[u8]>,
}

/// Context for a validated environment command result.
#[derive(Debug, Clone)]
pub struct ResultContext {
    pub session_id: String,
    pub instruction_version: u64,
    pub command_id: String,
    pub status: CommandResultStatus,
    pub code: Option<String>,
}

/// Side-effecting instructions returned by an agent. The core validates every
/// directive before accepting it; an invalid directive closes the session with
/// a protocol error instead of sending malformed output to the client.
#[derive(Debug, Clone, PartialEq)]
pub enum AgentDirective {
    CommandUpdates(Vec<CommandUpdate>),
    BeginSafety { check_id: String },
    FinishSafety { check_id: String, outcome: String },
}

/// Agent callback interface. Implementations must be `Send + Sync` and should
/// return promptly; long-running inference belongs on the agent's own worker
/// task, with results posted back through the session send path.
pub trait CommandAgent: Send + Sync {
    fn on_instruction(&self, _context: &InstructionContext) -> Vec<AgentDirective> {
        Vec::new()
    }

    fn on_frame(&self, _context: &FrameContext) -> Vec<AgentDirective> {
        Vec::new()
    }

    /// Called after `on_frame` with the reconstructed H.264 access unit when
    /// one is available. Agents that call a remote vision model should hand
    /// work off asynchronously and expose results through [`Self::poll`].
    fn on_video_frame(&self, _context: &VideoFrameContext) -> Vec<AgentDirective> {
        Vec::new()
    }

    fn on_result(&self, _context: &ResultContext) -> Vec<AgentDirective> {
        Vec::new()
    }

    /// Drain directives produced asynchronously since the last poll. The
    /// gateway polls active sessions periodically and applies returned
    /// directives through the same validated core path.
    fn poll(&self, _session_id: &str) -> Vec<AgentDirective> {
        Vec::new()
    }

    /// Release any per-session state when the gateway has closed a session.
    fn forget_session(&self, _session_id: &str) {}
}

/// Agent that accepts instructions and results without emitting commands.
/// Useful when an external orchestrator only consumes receipts/results through
/// another channel or when media-only sessions are desired.
#[derive(Debug, Default)]
pub struct NoopAgent;

impl CommandAgent for NoopAgent {}

const LOOPBACK_PREFIX: &str = "Loopback: ";

#[derive(Debug, Clone)]
struct PendingInstruction {
    version: u64,
    frame_generation: u64,
    text: String,
}

#[derive(Debug, Default)]
struct LoopbackState {
    pending: Option<PendingInstruction>,
    next_command: u64,
}

/// Deterministic backend used for local development, smoke tests and demos.
///
/// An accepted instruction cancels any earlier pending loopback work. When the
/// first video frame of the instruction's post-invalidation context arrives,
/// the agent emits one `computer.label` command carrying that exact frame
/// timestamp. The label contains the instruction text prefixed with
/// `"Loopback: "` (truncated to the 8192 UTF-16-unit command text limit).
#[derive(Debug, Default)]
pub struct LoopbackAgent {
    state: Mutex<LoopbackState>,
}

impl LoopbackAgent {
    pub fn new() -> Self {
        Self::default()
    }
}

impl CommandAgent for LoopbackAgent {
    fn on_instruction(&self, context: &InstructionContext) -> Vec<AgentDirective> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        state.pending = Some(PendingInstruction {
            version: context.instruction_version,
            frame_generation: context.frame_generation,
            text: context.text.clone(),
        });
        Vec::new()
    }

    fn on_frame(&self, context: &FrameContext) -> Vec<AgentDirective> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let Some(pending) = state.pending.clone() else {
            return Vec::new();
        };
        if pending.version != context.instruction_version
            || pending.frame_generation != context.frame.generation
        {
            return Vec::new();
        }

        // Consume the instruction only once a post-instruction frame exists.
        state.pending = None;
        state.next_command = state.next_command.wrapping_add(1);
        let command_id = format!("loopback-{}", state.next_command);
        let label_text = truncate_loopback_label(&pending.text);
        let stamp = context.frame.capture_ms;
        let updates = vec![
            CommandUpdate::begin(
                command_id.clone(),
                Some("computer.label".to_owned()),
                Some(stamp),
            ),
            CommandUpdate::ready(
                command_id,
                "computer.label",
                json!({ "type": "computer.label", "text": label_text }),
                Some(stamp),
            ),
        ];
        vec![AgentDirective::CommandUpdates(updates)]
    }
}

fn truncate_loopback_label(text: &str) -> String {
    let max_units = MAX_INSTRUCTION_UTF16;
    let prefix_units = LOOPBACK_PREFIX.encode_utf16().count();
    let mut label = String::with_capacity(LOOPBACK_PREFIX.len() + text.len().min(1024));
    label.push_str(LOOPBACK_PREFIX);
    let mut units = prefix_units;
    for character in text.chars() {
        let char_units = character.len_utf16();
        if units + char_units > max_units {
            break;
        }
        label.push(character);
        units += char_units;
    }
    label
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::frame_timing::{FrameIndex, FrameTiming};

    fn instruction(text: &str, version: u64, generation: u64) -> InstructionContext {
        InstructionContext {
            session_id: "sess".into(),
            instruction_version: version,
            frame_generation: generation,
            text: text.into(),
        }
    }

    fn frame_context(stamp: FrameStamp, version: u64) -> FrameContext {
        FrameContext {
            session_id: "sess".into(),
            instruction_version: version,
            frame: stamp,
        }
    }

    #[test]
    fn test_loopback_agent_waits_for_post_instruction_frame() {
        let agent = LoopbackAgent::new();
        let frames = FrameIndex::new();

        let pre = frames
            .record(FrameTiming {
                capture_ms: 1_000,
                elapsed_us: 1,
            })
            .unwrap();
        // Instruction invalidates earlier context before the agent observes it.
        frames.invalidate();
        assert!(agent
            .on_instruction(&instruction("open the menu", 1, frames.generation()))
            .is_empty());
        assert!(agent.on_frame(&frame_context(pre, 1)).is_empty());

        let post = frames
            .record(FrameTiming {
                capture_ms: 1_100,
                elapsed_us: 2,
            })
            .unwrap();
        assert_eq!(post.generation, 1);
        let directives = agent.on_frame(&frame_context(post, 1));
        assert_eq!(directives.len(), 1);
        let AgentDirective::CommandUpdates(updates) = &directives[0] else {
            panic!("expected command updates");
        };
        assert_eq!(updates.len(), 2);
        match &updates[0] {
            CommandUpdate::Begin {
                command_id,
                command_type,
                capture_ms,
            } => {
                assert_eq!(command_id, "loopback-1");
                assert_eq!(command_type.as_deref(), Some("computer.label"));
                assert_eq!(*capture_ms, Some(1_100));
            }
            other => panic!("unexpected first update: {other:?}"),
        }
        match &updates[1] {
            CommandUpdate::Ready {
                command_id,
                command_type,
                command,
                capture_ms,
            } => {
                assert_eq!(command_id, "loopback-1");
                assert_eq!(command_type.as_deref(), Some("computer.label"));
                assert_eq!(capture_ms, &Some(1_100));
                let command = command.as_ref().expect("ready must carry a command");
                assert_eq!(command["type"], "computer.label");
                assert_eq!(command["text"], "Loopback: open the menu");
            }
            other => panic!("unexpected second update: {other:?}"),
        }

        // Instruction consumed: a later frame emits nothing.
        let later = frames
            .record(FrameTiming {
                capture_ms: 1_200,
                elapsed_us: 3,
            })
            .unwrap();
        assert!(agent.on_frame(&frame_context(later, 1)).is_empty());
    }

    #[test]
    fn test_loopback_agent_new_instruction_supersedes_and_truncates() {
        let agent = LoopbackAgent::new();
        let frames = FrameIndex::new();
        frames.invalidate();
        agent.on_instruction(&instruction(&"x".repeat(MAX_INSTRUCTION_UTF16), 1, 1));
        frames.invalidate();
        let text = "😀".repeat(MAX_INSTRUCTION_UTF16);
        agent.on_instruction(&instruction(&text, 2, 2));

        let stale = FrameStamp {
            capture_ms: 10,
            elapsed_us: 1,
            generation: 1,
        };
        assert!(agent.on_frame(&frame_context(stale, 2)).is_empty());

        let fresh = frames
            .record(FrameTiming {
                capture_ms: 20,
                elapsed_us: 1,
            })
            .unwrap();
        let directives = agent.on_frame(&frame_context(fresh, 2));
        let AgentDirective::CommandUpdates(updates) = &directives[0] else {
            panic!("expected updates");
        };
        let CommandUpdate::Ready { command, .. } = &updates[1] else {
            panic!("expected ready");
        };
        let command = command.as_ref().expect("ready must carry a command");
        let label = command["text"].as_str().unwrap();
        assert!(label.starts_with("Loopback: "));
        assert!(label.encode_utf16().count() <= MAX_INSTRUCTION_UTF16);
        assert!(label.ends_with('😀'));
        // The entire emoji was dropped if it would exceed the budget, never half.
        assert!(label.is_char_boundary(label.len()));
    }

    #[test]
    fn test_loopback_agent_ignores_stale_version_and_results() {
        let agent = LoopbackAgent::new();
        agent.on_instruction(&instruction("new", 2, 5));
        let frame = FrameStamp {
            capture_ms: 50,
            elapsed_us: 0,
            generation: 5,
        };
        assert!(agent.on_frame(&frame_context(frame, 1)).is_empty());
        let result = ResultContext {
            session_id: "sess".into(),
            instruction_version: 2,
            command_id: "loopback-1".into(),
            status: CommandResultStatus::Succeeded,
            code: None,
        };
        assert!(agent.on_result(&result).is_empty());
        assert_eq!(agent.on_frame(&frame_context(frame, 2)).len(), 1);
        let _ = NoopAgent.on_instruction(&instruction("ignored", 1, 0));
    }
}
