//! WebRTC media gateway runtime.
//!
//! One [`MediaGateway`] owns a bounded session table. Negotiation creates one
//! `RTCPeerConnection` per session with:
//!
//! * a bidirectional Opus audio path (receive track + local echo track),
//! * a bidirectional H.264 video path (receive track + local echo track) with
//!   STIME v3 SEI extraction,
//! * one ordered, reliable data channel carrying the JSON protocol.
//!
//! The data channel and both media directions are active concurrently, giving
//! Skydive-style full-duplex operation: commands/results cross the data
//! channel while audio and video keep flowing. The default media bridge echoes
//! inbound RTP on the matching local track so a single connection exercises
//! both directions without external media files or codec transcoding.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, Weak};
use std::time::{Duration, Instant};

use serde::Serialize;
use thiserror::Error;
use tokio::sync::{mpsc, OwnedSemaphorePermit, Semaphore};
use uuid::Uuid;
use webrtc::api::interceptor_registry::register_default_interceptors;
use webrtc::api::media_engine::{MediaEngine, MIME_TYPE_H264, MIME_TYPE_OPUS};
use webrtc::api::APIBuilder;
use webrtc::data_channel::data_channel_init::RTCDataChannelInit;
use webrtc::data_channel::data_channel_message::DataChannelMessage;
use webrtc::data_channel::data_channel_state::RTCDataChannelState;
use webrtc::data_channel::RTCDataChannel;
use webrtc::ice_transport::ice_server::RTCIceServer;
use webrtc::interceptor::registry::Registry;
use webrtc::peer_connection::configuration::RTCConfiguration;
use webrtc::peer_connection::peer_connection_state::RTCPeerConnectionState;
use webrtc::peer_connection::sdp::session_description::RTCSessionDescription;
use webrtc::peer_connection::RTCPeerConnection;
use webrtc::rtcp::payload_feedbacks::picture_loss_indication::PictureLossIndication;
use webrtc::rtp_transceiver::rtp_codec::{RTCRtpCodecCapability, RTPCodecType};
use webrtc::track::track_local::track_local_static_rtp::TrackLocalStaticRTP;
use webrtc::track::track_local::{TrackLocal, TrackLocalWriter};
use webrtc::track::track_remote::TrackRemote;

use crate::agent::CommandAgent;
use crate::core::{CloseReason, CoreActions, CoreSnapshot, SessionCore, SessionStats};
use crate::frame_timing::{FrameIndex, H264RtpAssembler};
use crate::protocol::{SignalAnswer, SignalRequest};

const DATA_CHANNEL_LABEL: &str = "";
const CLOSE_DRAIN_DELAY: Duration = Duration::from_millis(150);
const PLI_INTERVAL: Duration = Duration::from_secs(2);
const AGENT_POLL_INTERVAL: Duration = Duration::from_millis(20);
const DEFAULT_NEGOTIATION_TIMEOUT: Duration = Duration::from_secs(15);
const DEFAULT_MAX_SESSIONS: usize = 64;
const DEFAULT_STREAM_ID: &str = "uc-gateway";

/// ICE server configuration (STUN/TURN URLs plus optional TURN credentials).
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct IceServerConfig {
    pub urls: Vec<String>,
    pub username: String,
    pub credential: String,
}

/// Gateway media runtime configuration.
#[derive(Debug, Clone)]
pub struct MediaGatewayConfig {
    pub ice_servers: Vec<IceServerConfig>,
    pub max_sessions: usize,
    pub negotiation_timeout: Duration,
    pub stream_id: String,
}

impl Default for MediaGatewayConfig {
    fn default() -> Self {
        Self {
            ice_servers: Vec::new(),
            max_sessions: DEFAULT_MAX_SESSIONS,
            negotiation_timeout: DEFAULT_NEGOTIATION_TIMEOUT,
            stream_id: DEFAULT_STREAM_ID.to_owned(),
        }
    }
}

/// Errors returned by [`MediaGateway::negotiate`]. HTTP maps these to stable
/// status codes; internal WebRTC details are never echoed to clients.
#[derive(Debug, Error)]
pub enum GatewayError {
    #[error("invalid request: {0}")]
    InvalidRequest(String),
    #[error("too many active sessions")]
    TooManySessions,
    #[error("session negotiation timed out")]
    Timeout,
    #[error("WebRTC transport error: {0}")]
    WebRtc(String),
}

/// Serialisable media packet counters for one session.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
pub struct MediaStats {
    pub audio_packets_in: u64,
    pub audio_packets_out: u64,
    pub audio_bytes_in: u64,
    pub audio_bytes_out: u64,
    pub video_packets_in: u64,
    pub video_packets_out: u64,
    pub video_bytes_in: u64,
    pub video_bytes_out: u64,
    pub data_messages_in: u64,
    pub data_messages_out: u64,
    pub data_bytes_in: u64,
    pub data_bytes_out: u64,
}

/// Read-only session view returned by the status HTTP endpoint.
#[derive(Debug, Clone, Serialize)]
pub struct SessionSnapshot {
    pub id: String,
    pub state: String,
    pub connection_state: String,
    pub close_reason: Option<String>,
    pub instruction_version: u64,
    pub frame_generation: u64,
    pub frames_indexed: usize,
    pub frames_received: u64,
    pub last_frame_capture_ms: Option<u64>,
    pub pending_results: usize,
    pub safety_active: bool,
    pub batch_seq_next: u64,
    pub last_batch_seq: Option<u64>,
    pub stats: SessionStats,
    pub media: MediaStats,
    pub age_ms: u64,
}

#[derive(Debug, Default)]
struct MediaCounters {
    audio_packets_in: AtomicU64,
    audio_packets_out: AtomicU64,
    audio_bytes_in: AtomicU64,
    audio_bytes_out: AtomicU64,
    video_packets_in: AtomicU64,
    video_packets_out: AtomicU64,
    video_bytes_in: AtomicU64,
    video_bytes_out: AtomicU64,
    data_messages_in: AtomicU64,
    data_messages_out: AtomicU64,
    data_bytes_in: AtomicU64,
    data_bytes_out: AtomicU64,
}

impl MediaCounters {
    fn record_in(&self, kind: RTPCodecType, bytes: u64) {
        let (packets, total) = if kind == RTPCodecType::Audio {
            (&self.audio_packets_in, &self.audio_bytes_in)
        } else {
            (&self.video_packets_in, &self.video_bytes_in)
        };
        packets.fetch_add(1, Ordering::Relaxed);
        total.fetch_add(bytes, Ordering::Relaxed);
    }

    fn record_out(&self, kind: RTPCodecType, bytes: u64) {
        let (packets, total) = if kind == RTPCodecType::Audio {
            (&self.audio_packets_out, &self.audio_bytes_out)
        } else {
            (&self.video_packets_out, &self.video_bytes_out)
        };
        packets.fetch_add(1, Ordering::Relaxed);
        total.fetch_add(bytes, Ordering::Relaxed);
    }

    fn snapshot(&self) -> MediaStats {
        MediaStats {
            audio_packets_in: self.audio_packets_in.load(Ordering::Relaxed),
            audio_packets_out: self.audio_packets_out.load(Ordering::Relaxed),
            audio_bytes_in: self.audio_bytes_in.load(Ordering::Relaxed),
            audio_bytes_out: self.audio_bytes_out.load(Ordering::Relaxed),
            video_packets_in: self.video_packets_in.load(Ordering::Relaxed),
            video_packets_out: self.video_packets_out.load(Ordering::Relaxed),
            video_bytes_in: self.video_bytes_in.load(Ordering::Relaxed),
            video_bytes_out: self.video_bytes_out.load(Ordering::Relaxed),
            data_messages_in: self.data_messages_in.load(Ordering::Relaxed),
            data_messages_out: self.data_messages_out.load(Ordering::Relaxed),
            data_bytes_in: self.data_bytes_in.load(Ordering::Relaxed),
            data_bytes_out: self.data_bytes_out.load(Ordering::Relaxed),
        }
    }
}

/// Cloneable handle to the gateway's realtime media subsystem.
#[derive(Clone)]
pub struct MediaGateway {
    inner: Arc<GatewayInner>,
}

struct GatewayInner {
    config: MediaGatewayConfig,
    agent: Arc<dyn CommandAgent>,
    slots: Arc<Semaphore>,
    sessions: Mutex<HashMap<String, Arc<SessionRuntime>>>,
}

impl MediaGateway {
    pub fn new(config: MediaGatewayConfig, agent: Arc<dyn CommandAgent>) -> Self {
        let max_sessions = config.max_sessions;
        Self {
            inner: Arc::new(GatewayInner {
                config,
                agent,
                slots: Arc::new(Semaphore::new(max_sessions)),
                sessions: Mutex::new(HashMap::new()),
            }),
        }
    }

    /// Convenience constructor with the deterministic frame-linked loopback
    /// agent used for local development and protocol tests.
    pub fn with_loopback_agent(config: MediaGatewayConfig) -> Self {
        Self::new(config, Arc::new(crate::agent::LoopbackAgent::new()))
    }

    pub fn config(&self) -> &MediaGatewayConfig {
        &self.inner.config
    }

    pub fn session_count(&self) -> usize {
        self.inner
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .len()
    }

    pub fn session_ids(&self) -> Vec<String> {
        self.inner
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .keys()
            .cloned()
            .collect()
    }

    /// Negotiate one SDP offer into an active media session.
    pub async fn negotiate(&self, request: SignalRequest) -> Result<SignalAnswer, GatewayError> {
        let permit = self
            .inner
            .slots
            .clone()
            .try_acquire_owned()
            .map_err(|_| GatewayError::TooManySessions)?;

        let offer = RTCSessionDescription::offer(request.offer_sdp.clone()).map_err(|_| {
            GatewayError::InvalidRequest("offer is not a valid SDP description".into())
        })?;
        let session_id = Uuid::new_v4().to_string();
        let (runtime, answer_sdp) = build_runtime(
            Arc::clone(&self.inner),
            session_id.clone(),
            &request,
            permit,
            offer,
        )
        .await?;

        if runtime.is_cleaned_up() {
            return Err(GatewayError::WebRtc(
                "session closed during negotiation".to_owned(),
            ));
        }

        self.inner
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .insert(session_id.clone(), runtime);
        tracing::info!(session_id = %session_id, "realtime media session negotiated");

        Ok(SignalAnswer {
            session_id,
            answer_sdp,
        })
    }

    pub fn session_snapshot(&self, id: &str) -> Option<SessionSnapshot> {
        let runtime = self
            .inner
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .get(id)
            .cloned()?;
        Some(runtime.snapshot())
    }

    /// Snapshot every active session, newest first. Used by the dashboard's
    /// realtime monitor and the authenticated session-list endpoint.
    pub fn session_snapshots(&self) -> Vec<SessionSnapshot> {
        let runtimes: Vec<Arc<SessionRuntime>> = self
            .inner
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .values()
            .cloned()
            .collect();
        let mut snapshots: Vec<SessionSnapshot> =
            runtimes.iter().map(|runtime| runtime.snapshot()).collect();
        snapshots.sort_by_key(|snapshot| snapshot.age_ms);
        snapshots
    }

    /// Force-close one session from the operator side.
    pub fn close_session(&self, id: &str, reason: CloseReason) -> bool {
        let runtime = self
            .inner
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .get(id)
            .cloned();
        let Some(runtime) = runtime else {
            return false;
        };
        let actions = runtime
            .lock_core()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .force_close(reason);
        runtime.enqueue_actions(actions);
        true
    }

    /// Close all sessions and wait for their peer connections to shut down.
    pub async fn shutdown(&self) {
        let runtimes: Vec<Arc<SessionRuntime>> = self
            .inner
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .values()
            .cloned()
            .collect();
        for runtime in &runtimes {
            let actions = runtime
                .lock_core()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .force_close(CloseReason::ServerClosed);
            runtime.enqueue_actions(actions);
        }
        for _ in 0..40 {
            if runtimes.iter().all(|runtime| runtime.is_cleaned_up()) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        for runtime in &runtimes {
            runtime.finish_close(Some(CloseReason::ServerClosed)).await;
        }
    }
}

struct SessionRuntime {
    id: String,
    gateway: Weak<GatewayInner>,
    agent: Arc<dyn CommandAgent>,
    core: Mutex<SessionCore>,
    frames: Arc<FrameIndex>,
    counters: Arc<MediaCounters>,
    peer_connection: Arc<RTCPeerConnection>,
    audio_track: Option<Arc<TrackLocalStaticRTP>>,
    video_track: Option<Arc<TrackLocalStaticRTP>>,
    outbound_tx: Mutex<Option<mpsc::UnboundedSender<String>>>,
    channel: Mutex<Option<Arc<RTCDataChannel>>>,
    channel_attached: AtomicBool,
    channel_opened: AtomicBool,
    close_scheduled: AtomicBool,
    cleaned_up: AtomicBool,
    connection_state: Mutex<String>,
    created_at: Instant,
    _permit: OwnedSemaphorePermit,
}

impl SessionRuntime {
    fn lock_core(&self) -> std::sync::LockResult<std::sync::MutexGuard<'_, SessionCore>> {
        self.core.lock()
    }

    fn is_cleaned_up(&self) -> bool {
        self.cleaned_up.load(Ordering::Acquire)
    }

    fn enqueue_actions(self: &Arc<Self>, actions: CoreActions) {
        if !actions.outbound.is_empty() {
            self.send_lines(actions.outbound);
        }
        if let Some(reason) = actions.close {
            self.schedule_close(reason);
        }
    }

    fn send_lines(&self, lines: Vec<String>) {
        let tx = self
            .outbound_tx
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .clone();
        if let Some(tx) = tx {
            for line in lines {
                if tx.send(line).is_err() {
                    break;
                }
            }
        }
    }

    fn handle_channel_open(self: &Arc<Self>) {
        if self.channel_opened.swap(true, Ordering::AcqRel) {
            return;
        }
        let actions = self
            .lock_core()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .on_channel_open();
        self.enqueue_actions(actions);
    }

    fn handle_channel_message(self: &Arc<Self>, message: DataChannelMessage) {
        self.counters
            .data_messages_in
            .fetch_add(1, Ordering::Relaxed);
        self.counters
            .data_bytes_in
            .fetch_add(message.data.len() as u64, Ordering::Relaxed);
        let actions = self
            .lock_core()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .on_client_message(
                &message.data,
                !message.is_string,
                &self.frames,
                self.agent.as_ref(),
            );
        self.enqueue_actions(actions);
    }

    fn attach_channel(self: &Arc<Self>, channel: Arc<RTCDataChannel>) {
        if self
            .channel_attached
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
        {
            tracing::debug!(session_id = %self.id, "ignoring extra data channel");
            return;
        }
        *self
            .channel
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(Arc::clone(&channel));

        let (tx, mut rx) = mpsc::unbounded_channel::<String>();
        *self
            .outbound_tx
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(tx);

        // Single writer preserves the exact ordering produced by the session
        // core across receipts, commands, errors and close events.
        let counters = Arc::clone(&self.counters);
        let writer_channel = Arc::clone(&channel);
        tokio::spawn(async move {
            while let Some(text) = rx.recv().await {
                let bytes = text.len() as u64;
                match writer_channel.send_text(text).await {
                    Ok(_) => {
                        counters.data_messages_out.fetch_add(1, Ordering::Relaxed);
                        counters.data_bytes_out.fetch_add(bytes, Ordering::Relaxed);
                    }
                    Err(error) => {
                        tracing::debug!(%error, "realtime data channel send failed");
                        break;
                    }
                }
            }
        });

        let weak_for_message = Arc::downgrade(self);
        channel.on_message(Box::new(move |message: DataChannelMessage| {
            let weak = weak_for_message.clone();
            Box::pin(async move {
                if let Some(runtime) = weak.upgrade() {
                    runtime.handle_channel_message(message);
                }
            })
        }));

        let weak_for_open = Arc::downgrade(self);
        channel.on_open(Box::new(move || {
            let weak = weak_for_open.clone();
            Box::pin(async move {
                if let Some(runtime) = weak.upgrade() {
                    runtime.handle_channel_open();
                }
            })
        }));

        let weak_for_close = Arc::downgrade(self);
        channel.on_close(Box::new(move || {
            let weak = weak_for_close.clone();
            Box::pin(async move {
                let Some(runtime) = weak.upgrade() else {
                    return;
                };
                tracing::debug!(session_id = %runtime.id, "realtime data channel closed");
                if runtime.is_cleaned_up() || runtime.close_scheduled.load(Ordering::Acquire) {
                    return;
                }
                runtime.begin_unexpected_close().await;
            })
        }));

        if channel.ready_state() == RTCDataChannelState::Open {
            // In-band channels can already be open when on_data_channel fires.
            self.handle_channel_open();
        }
    }

    fn spawn_media_loop(self: &Arc<Self>, track: Arc<TrackRemote>) {
        let kind = track.kind();
        let ssrc = track.ssrc();
        let output_track = if kind == RTPCodecType::Audio {
            self.audio_track.clone()
        } else if kind == RTPCodecType::Video {
            self.video_track.clone()
        } else {
            None
        };

        if kind == RTPCodecType::Video {
            let pc_weak = Arc::downgrade(&self.peer_connection);
            tokio::spawn(async move {
                let mut interval = tokio::time::interval(PLI_INTERVAL);
                loop {
                    // First tick is immediate so a new video track requests a
                    // keyframe right away; subsequent ticks repeat every 2s.
                    interval.tick().await;
                    let Some(pc) = pc_weak.upgrade() else {
                        break;
                    };
                    if pc.connection_state() == RTCPeerConnectionState::Closed {
                        break;
                    }
                    let pli: Box<dyn webrtc::rtcp::packet::Packet + Send + Sync> =
                        Box::new(PictureLossIndication {
                            sender_ssrc: 0,
                            media_ssrc: ssrc,
                        });
                    if pc.write_rtcp(&[pli]).await.is_err() {
                        break;
                    }
                }
            });
        }

        let weak = Arc::downgrade(self);
        tokio::spawn(async move {
            let mut assembler = H264RtpAssembler::new();
            loop {
                let Ok((packet, _)) = track.read_rtp().await else {
                    break;
                };
                let Some(runtime) = weak.upgrade() else {
                    break;
                };
                if runtime.is_cleaned_up() {
                    break;
                }
                let bytes = packet.payload.len() as u64;
                runtime.counters.record_in(kind, bytes);
                if let Some(output_track) = &output_track {
                    if output_track.write_rtp(&packet).await.is_ok() {
                        runtime.counters.record_out(kind, bytes);
                    }
                }
                if kind == RTPCodecType::Video {
                    for unit in assembler.push_rtp_payload(
                        packet.header.timestamp,
                        packet.header.marker,
                        &packet.payload,
                    ) {
                        if let Some(timing) = unit.timing {
                            let actions = runtime
                                .lock_core()
                                .unwrap_or_else(|poisoned| poisoned.into_inner())
                                .on_video_access_unit(
                                    timing,
                                    Arc::from(unit.annexb),
                                    &runtime.frames,
                                    runtime.agent.as_ref(),
                                );
                            runtime.enqueue_actions(actions);
                        }
                    }
                }
            }
        });
    }

    fn schedule_close(self: &Arc<Self>, _reason: CloseReason) {
        if self.close_scheduled.swap(true, Ordering::AcqRel) {
            return;
        }
        let runtime = Arc::clone(self);
        let has_channel = self
            .outbound_tx
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .is_some();
        tokio::spawn(async move {
            if has_channel {
                // Let the ordered SCTP stream flush session.closed / error
                // events before the peer connection tears down.
                tokio::time::sleep(CLOSE_DRAIN_DELAY).await;
            }
            runtime.finish_close(None).await;
        });
    }

    async fn begin_unexpected_close(self: &Arc<Self>) {
        if self.is_cleaned_up() || self.close_scheduled.swap(true, Ordering::AcqRel) {
            return;
        }
        self.finish_close(None).await;
    }

    async fn finish_close(self: &Arc<Self>, reason: Option<CloseReason>) {
        if self.cleaned_up.swap(true, Ordering::AcqRel) {
            return;
        }
        self.outbound_tx
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        self.agent.forget_session(&self.id);
        {
            let mut core = self
                .lock_core()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            core.on_transport_closed(reason.unwrap_or(CloseReason::ServerClosed));
        }
        if let Some(gateway) = self.gateway.upgrade() {
            let mut sessions = gateway
                .sessions
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if sessions
                .get(&self.id)
                .is_some_and(|existing| Arc::ptr_eq(existing, self))
            {
                sessions.remove(&self.id);
            }
        }
        let _ = self.peer_connection.close().await;
        self.channel
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        tracing::info!(session_id = %self.id, "realtime media session closed");
    }

    fn snapshot(&self) -> SessionSnapshot {
        let core: CoreSnapshot = self
            .lock_core()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .snapshot();
        let frames = self.frames.stats();
        SessionSnapshot {
            id: self.id.clone(),
            state: core.phase.as_str().to_owned(),
            connection_state: self
                .connection_state
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .clone(),
            close_reason: core.close_reason.map(|reason| reason.as_str().to_owned()),
            instruction_version: core.instruction_version,
            frame_generation: frames.generation,
            frames_indexed: frames.recent_len,
            frames_received: core.stats.frames_received,
            last_frame_capture_ms: frames.last_capture_ms,
            pending_results: core.pending_results,
            safety_active: core.safety_active,
            batch_seq_next: core.batch_seq_next,
            last_batch_seq: core.last_batch_seq,
            stats: core.stats,
            media: self.counters.snapshot(),
            age_ms: self.created_at.elapsed().as_millis() as u64,
        }
    }
}

fn webrtc_error(error: impl std::fmt::Display) -> GatewayError {
    GatewayError::WebRtc(error.to_string())
}

fn spawn_agent_poller(runtime: Weak<SessionRuntime>) {
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(AGENT_POLL_INTERVAL);
        interval.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            interval.tick().await;
            let Some(runtime) = runtime.upgrade() else {
                break;
            };
            if runtime.is_cleaned_up() {
                break;
            }
            let directives = runtime.agent.poll(&runtime.id);
            if directives.is_empty() {
                continue;
            }
            let actions = runtime
                .lock_core()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .apply_agent_directives(directives);
            runtime.enqueue_actions(actions);
        }
    });
}

fn sdp_has_media(sdp: &str, kind: &str) -> bool {
    let prefix = format!("m={kind} ");
    sdp.lines().any(|line| line.trim_end().starts_with(&prefix))
}

fn connection_state_str(state: RTCPeerConnectionState) -> &'static str {
    match state {
        RTCPeerConnectionState::New => "new",
        RTCPeerConnectionState::Connecting => "connecting",
        RTCPeerConnectionState::Connected => "connected",
        RTCPeerConnectionState::Disconnected => "disconnected",
        RTCPeerConnectionState::Failed => "failed",
        RTCPeerConnectionState::Closed => "closed",
        RTCPeerConnectionState::Unspecified => "unspecified",
    }
}

fn rtc_ice_servers(config: &[IceServerConfig]) -> Vec<RTCIceServer> {
    config
        .iter()
        .filter(|server| !server.urls.is_empty())
        .map(|server| RTCIceServer {
            urls: server.urls.clone(),
            username: server.username.clone(),
            credential: server.credential.clone(),
        })
        .collect()
}

async fn build_runtime(
    gateway: Arc<GatewayInner>,
    session_id: String,
    request: &SignalRequest,
    permit: OwnedSemaphorePermit,
    offer: RTCSessionDescription,
) -> Result<(Arc<SessionRuntime>, String), GatewayError> {
    let mut media_engine = MediaEngine::default();
    media_engine
        .register_default_codecs()
        .map_err(webrtc_error)?;
    let mut registry = Registry::new();
    registry = register_default_interceptors(registry, &mut media_engine).map_err(webrtc_error)?;
    let api = APIBuilder::new()
        .with_media_engine(media_engine)
        .with_interceptor_registry(registry)
        .build();

    let rtc_config = RTCConfiguration {
        ice_servers: rtc_ice_servers(&gateway.config.ice_servers),
        ..Default::default()
    };
    let peer_connection = Arc::new(
        api.new_peer_connection(rtc_config)
            .await
            .map_err(webrtc_error)?,
    );

    let has_audio = sdp_has_media(&request.offer_sdp, "audio");
    let has_video = sdp_has_media(&request.offer_sdp, "video");
    let audio_track = has_audio.then(|| {
        Arc::new(TrackLocalStaticRTP::new(
            RTCRtpCodecCapability {
                mime_type: MIME_TYPE_OPUS.to_owned(),
                clock_rate: 48_000,
                channels: 2,
                ..Default::default()
            },
            "audio".to_owned(),
            gateway.config.stream_id.clone(),
        ))
    });
    let video_track = has_video.then(|| {
        Arc::new(TrackLocalStaticRTP::new(
            RTCRtpCodecCapability {
                mime_type: MIME_TYPE_H264.to_owned(),
                clock_rate: 90_000,
                ..Default::default()
            },
            "video".to_owned(),
            gateway.config.stream_id.clone(),
        ))
    });

    let runtime = Arc::new(SessionRuntime {
        id: session_id.clone(),
        gateway: Arc::downgrade(&gateway),
        agent: Arc::clone(&gateway.agent),
        core: Mutex::new(SessionCore::new(session_id)),
        frames: Arc::new(FrameIndex::new()),
        counters: Arc::new(MediaCounters::default()),
        peer_connection: Arc::clone(&peer_connection),
        audio_track: audio_track.clone(),
        video_track: video_track.clone(),
        outbound_tx: Mutex::new(None),
        channel: Mutex::new(None),
        channel_attached: AtomicBool::new(false),
        channel_opened: AtomicBool::new(false),
        close_scheduled: AtomicBool::new(false),
        cleaned_up: AtomicBool::new(false),
        connection_state: Mutex::new(
            connection_state_str(peer_connection.connection_state()).to_owned(),
        ),
        created_at: Instant::now(),
        _permit: permit,
    });
    spawn_agent_poller(Arc::downgrade(&runtime));

    // Register peer-connection callbacks before the remote description can
    // surface tracks or a data channel.
    {
        let weak = Arc::downgrade(&runtime);
        peer_connection.on_track(Box::new(move |track, _receiver, _transceiver| {
            let weak = weak.clone();
            Box::pin(async move {
                if let Some(runtime) = weak.upgrade() {
                    runtime.spawn_media_loop(track);
                }
            })
        }));
    }
    {
        let weak = Arc::downgrade(&runtime);
        peer_connection.on_data_channel(Box::new(move |channel| {
            let weak = weak.clone();
            Box::pin(async move {
                if let Some(runtime) = weak.upgrade() {
                    runtime.attach_channel(channel);
                }
            })
        }));
    }
    {
        let weak = Arc::downgrade(&runtime);
        peer_connection.on_peer_connection_state_change(Box::new(move |state| {
            let weak = weak.clone();
            Box::pin(async move {
                let Some(runtime) = weak.upgrade() else {
                    return;
                };
                *runtime
                    .connection_state
                    .lock()
                    .unwrap_or_else(|poisoned| poisoned.into_inner()) =
                    connection_state_str(state).to_owned();
                match state {
                    RTCPeerConnectionState::Connected => {
                        tracing::info!(session_id = %runtime.id, "realtime peer connection connected");
                    }
                    RTCPeerConnectionState::Disconnected => {
                        tracing::warn!(session_id = %runtime.id, "realtime peer connection disconnected");
                    }
                    RTCPeerConnectionState::Failed => {
                        tracing::warn!(session_id = %runtime.id, "realtime peer connection failed");
                        runtime.begin_unexpected_close().await;
                    }
                    RTCPeerConnectionState::Closed => {
                        runtime.begin_unexpected_close().await;
                    }
                    _ => {}
                }
            })
        }));
    }

    // Add one local audio/video track when the offer has the matching media
    // section. TrackLocalStaticRTP binds the outbound SSRC/payload type after
    // negotiation, so the same inbound RTP payload can be echoed unchanged.
    if let Some(track) = &audio_track {
        let sender = peer_connection
            .add_track(Arc::clone(track) as Arc<dyn TrackLocal + Send + Sync>)
            .await
            .map_err(webrtc_error)?;
        tokio::spawn(async move {
            let mut buffer = [0u8; 1500];
            while sender.read(&mut buffer).await.is_ok() {}
        });
    }
    if let Some(track) = &video_track {
        let sender = peer_connection
            .add_track(Arc::clone(track) as Arc<dyn TrackLocal + Send + Sync>)
            .await
            .map_err(webrtc_error)?;
        tokio::spawn(async move {
            let mut buffer = [0u8; 1500];
            while sender.read(&mut buffer).await.is_ok() {}
        });
    }

    // Negotiated data channels are created locally with the negotiated id.
    // In-band channels arrive through on_data_channel once the offer is set.
    if let Some(channel_id) = request.data_channel_id {
        let init = RTCDataChannelInit {
            negotiated: Some(channel_id),
            ordered: Some(true),
            ..Default::default()
        };
        let channel = peer_connection
            .create_data_channel(DATA_CHANNEL_LABEL, Some(init))
            .await
            .map_err(webrtc_error)?;
        runtime.attach_channel(channel);
    }

    let timeout = gateway.config.negotiation_timeout;
    let negotiation = async {
        peer_connection
            .set_remote_description(offer)
            .await
            .map_err(|error| {
                tracing::warn!(error = %error, "realtime offer was rejected");
                GatewayError::InvalidRequest("offer could not be negotiated".to_owned())
            })?;
        let answer = peer_connection
            .create_answer(None)
            .await
            .map_err(webrtc_error)?;
        let mut gather_complete = peer_connection.gathering_complete_promise().await;
        peer_connection
            .set_local_description(answer)
            .await
            .map_err(webrtc_error)?;
        let _ = gather_complete.recv().await;
        let local = peer_connection
            .local_description()
            .await
            .ok_or_else(|| GatewayError::WebRtc("missing local description".to_owned()))?;
        if local.sdp.trim().is_empty() {
            return Err(GatewayError::WebRtc(
                "local SDP answer was empty".to_owned(),
            ));
        }
        Ok::<String, GatewayError>(local.sdp)
    };

    match tokio::time::timeout(timeout, negotiation).await {
        Ok(Ok(answer_sdp)) => Ok((runtime, answer_sdp)),
        Ok(Err(error)) => {
            // Suppress close callbacks from racing the cleanup below.
            runtime.cleaned_up.store(true, Ordering::Release);
            let _ = peer_connection.close().await;
            Err(error)
        }
        Err(_) => {
            runtime.cleaned_up.store(true, Ordering::Release);
            let _ = peer_connection.close().await;
            Err(GatewayError::Timeout)
        }
    }
}
