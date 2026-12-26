//! Realtime full-duplex audio, video and data media gateway.
//!
//! The crate implements a Skydive-shaped realtime session on the UltimateAgents
//! Gateway:
//!
//! * `POST /realtime/sd` negotiates one WebRTC session from an SDP offer and
//!   returns a session id plus an SDP answer.
//! * One peer connection carries audio, video and one ordered data channel.
//! * Audio and video RTP flow in both directions; the built-in loopback path
//!   echoes both tracks while the ordered data channel exchanges JSON events
//!   independently of the media streams.
//! * Video frames carry STIME v3 timing SEI metadata. Commands reference the
//!   exact captured frame (`input_video_capture_ntp_ms`), and a new instruction
//!   invalidates earlier frame context.
//!
//! See `crates/uc-media/README.md` for the protocol and deployment contract.

pub mod agent;
pub mod core;
pub mod decision;
pub mod frame_timing;
pub mod http;
pub mod protocol;
pub mod webrtc;

pub use agent::{
    AgentDirective, CommandAgent, FrameContext, InstructionContext, LoopbackAgent, NoopAgent,
    ResultContext, VideoFrameContext,
};
pub use core::{CloseReason, CoreActions, SessionCore, SessionPhase};
pub use decision::{
    DecisionAgentConfig, DecisionAgentError, HttpDecisionAgent, DEFAULT_DECISION_ENDPOINT,
    DEFAULT_DECISION_MAX_GOP_BYTES, DEFAULT_DECISION_TIMEOUT,
};
pub use frame_timing::{
    encode_stime_nal, h264_annexb_nal_types, h264_annexb_nal_units, parse_stime_nal,
    CompletedAccessUnit, FrameIndex, FrameStamp, FrameTiming, H264RtpAssembler,
    H264RtpDepacketizer,
};
pub use http::{router, MediaHttpConfig};
pub use protocol::{
    ClientEvent, CommandResult, CommandResultStatus, CommandStream, CommandUpdate, ProtocolError,
    SignalAnswer, SignalRequest, ValidatedUpdate,
};
pub use webrtc::{
    GatewayError, IceServerConfig, MediaGateway, MediaGatewayConfig, MediaStats, SessionSnapshot,
};
