//! Live integration test for the Valen decision service.
//!
//! Ignored by default because it needs the running Python service and a real
//! H.264 Annex-B GOP fixture. Run explicitly:
//!
//! ```text
//! UC_DECISION_TEST_H264=.tmp/test_settings.h264 \
//!   cargo test -p uc-media --test live_decision_service -- --ignored
//! ```
//!
//! The fixture should be an IDR-anchored H.264 access unit for a screenshot on
//! which "Appearance" is visible. The test drives the same `SessionCore` and
//! `HttpDecisionAgent` path used by the gateway, then checks that the real
//! model's commands arrive as a validated `computer.commands` event.

use std::env;
use std::fs;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::{Duration, Instant};

use bytes::Bytes;
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::mpsc;
use tokio::time::timeout;
use uc_media::{
    encode_stime_nal, h264_annexb_nal_units, CommandAgent, DecisionAgentConfig, FrameIndex,
    FrameTiming, HttpDecisionAgent, MediaGateway, MediaGatewayConfig, MediaHttpConfig, SessionCore,
};
use webrtc::api::interceptor_registry::register_default_interceptors;
use webrtc::api::media_engine::{MediaEngine, MIME_TYPE_H264};
use webrtc::api::APIBuilder;
use webrtc::data_channel::data_channel_init::RTCDataChannelInit;
use webrtc::data_channel::data_channel_message::DataChannelMessage;
use webrtc::interceptor::registry::Registry;
use webrtc::peer_connection::configuration::RTCConfiguration;
use webrtc::peer_connection::sdp::session_description::RTCSessionDescription;
use webrtc::rtp::header::Header;
use webrtc::rtp::packet::Packet;
use webrtc::rtp_transceiver::rtp_codec::RTCRtpCodecCapability;
use webrtc::rtp_transceiver::rtp_transceiver_direction::RTCRtpTransceiverDirection;
use webrtc::rtp_transceiver::RTCRtpTransceiverInit;
use webrtc::track::track_local::track_local_static_rtp::TrackLocalStaticRTP;
use webrtc::track::track_local::{TrackLocal, TrackLocalWriter};

#[tokio::test]
#[ignore = "requires a running decision service and UC_DECISION_TEST_H264 fixture"]
async fn test_live_valen_decision_service_through_rust_agent() {
    let endpoint = env::var("UC_MEDIA_DECISION_URL")
        .unwrap_or_else(|_| "http://127.0.0.1:8088/v1/decide".to_owned());
    let fixture_path =
        env::var("UC_DECISION_TEST_H264").expect("set UC_DECISION_TEST_H264 to an H.264 GOP file");
    let fixture = fs::read(&fixture_path).expect("read H.264 fixture");
    assert!(!fixture.is_empty(), "fixture must not be empty");

    let agent = HttpDecisionAgent::new(DecisionAgentConfig {
        endpoint,
        request_timeout: Duration::from_secs(45),
        max_gop_bytes: 8 * 1024 * 1024,
    })
    .expect("build decision agent");
    let frames = FrameIndex::new();
    let mut core = SessionCore::new("live-valen");
    core.on_channel_open();

    let instruction = json!({
        "type": "input.text.append",
        "event_id": "live-e1",
        "submission_id": "live-sub-1",
        "source": "typed",
        "text": "Click on the Appearance button"
    })
    .to_string();
    let ack = core.on_client_message(instruction.as_bytes(), false, &frames, &agent);
    assert_eq!(ack.outbound.len(), 1, "instruction should be accepted");

    let capture_ms = 1_800_000_000_000u64;
    let actions = core.on_video_access_unit(
        FrameTiming {
            capture_ms,
            elapsed_us: 42,
        },
        Arc::<[u8]>::from(fixture),
        &frames,
        &agent,
    );
    assert!(actions.outbound.is_empty(), "inference is asynchronous");

    let deadline = Instant::now() + Duration::from_secs(45);
    let directives = loop {
        let drained = agent.poll("live-valen");
        if !drained.is_empty() {
            break drained;
        }
        assert!(
            Instant::now() < deadline,
            "timed out waiting for real decision model response"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    };
    let actions = core.apply_agent_directives(directives);
    assert_eq!(actions.outbound.len(), 1, "expected one command batch");
    let event: Value = serde_json::from_str(&actions.outbound[0]).unwrap();
    assert_eq!(event["type"], "computer.commands");
    assert_eq!(event["batch_seq"], 0);
    let updates = event["updates"].as_array().unwrap();
    assert_eq!(updates.len(), 4, "{updates:?}");
    assert_eq!(updates[0]["op"], "begin");
    assert_eq!(updates[1]["op"], "ready");
    assert_eq!(updates[1]["command"]["type"], "computer.move");
    assert!(updates[1]["command"]["x"]["absolute"].as_i64().unwrap() > 0);
    assert!(updates[1]["command"]["y"]["absolute"].as_i64().unwrap() > 0);
    assert_eq!(updates[2]["op"], "begin");
    assert_eq!(updates[3]["op"], "ready");
    assert_eq!(updates[3]["command"]["type"], "computer.click");
    assert_eq!(updates[3]["command"]["button"], "left");
    assert_eq!(updates[0]["input_video_capture_ntp_ms"], capture_ms);
    assert_eq!(updates[3]["input_video_capture_ntp_ms"], capture_ms);
    assert_eq!(core.snapshot().pending_results, 2);
}

fn client_rtp_packet(seq: u16, timestamp: u32, payload: Vec<u8>, marker: bool) -> Packet {
    Packet {
        header: Header {
            version: 2,
            padding: false,
            extension: false,
            marker,
            payload_type: 0,
            sequence_number: seq,
            timestamp,
            ssrc: 0x5151_5151,
            ..Default::default()
        },
        payload: Bytes::from(payload),
    }
}

async fn post_signal(addr: SocketAddr, body: &[u8]) -> Result<Vec<u8>, String> {
    let mut stream = TcpStream::connect(addr)
        .await
        .map_err(|error| error.to_string())?;
    let request = format!(
        "POST /realtime/sd HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n",
        body.len()
    );
    stream
        .write_all(request.as_bytes())
        .await
        .map_err(|error| error.to_string())?;
    stream
        .write_all(body)
        .await
        .map_err(|error| error.to_string())?;
    let mut raw = Vec::new();
    stream
        .read_to_end(&mut raw)
        .await
        .map_err(|error| error.to_string())?;
    let split = raw
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .ok_or_else(|| "malformed HTTP response".to_owned())?;
    let header = std::str::from_utf8(&raw[..split]).map_err(|error| error.to_string())?;
    let status: u16 = header
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .and_then(|value| value.parse().ok())
        .ok_or_else(|| "missing HTTP status".to_owned())?;
    if status != 201 {
        return Err(format!(
            "signaling returned HTTP {status}: {}",
            String::from_utf8_lossy(&raw[split + 4..])
        ));
    }
    Ok(raw[split + 4..].to_vec())
}

fn packetize_access_unit(fixture: &[u8], timing_nal: &[u8]) -> Vec<(u16, Vec<u8>, bool)> {
    let mut packets: Vec<(u16, Vec<u8>, bool)> = Vec::new();
    let mut sequence = 1u16;
    let nals = std::iter::once(timing_nal).chain(h264_annexb_nal_units(fixture));
    for nal in nals {
        if nal.len() <= 1_100 {
            packets.push((sequence, nal.to_vec(), false));
            sequence = sequence.wrapping_add(1);
            continue;
        }
        let indicator = (nal[0] & 0xe0) | 28;
        let nal_type = nal[0] & 0x1f;
        let body = &nal[1..];
        let total = body.len().div_ceil(1_000);
        for (index, chunk) in body.chunks(1_000).enumerate() {
            let mut header = nal_type;
            if index == 0 {
                header |= 0x80;
            }
            if index + 1 == total {
                header |= 0x40;
            }
            let mut payload = Vec::with_capacity(2 + chunk.len());
            payload.push(indicator);
            payload.push(header);
            payload.extend_from_slice(chunk);
            packets.push((sequence, payload, false));
            sequence = sequence.wrapping_add(1);
        }
    }
    if let Some(last) = packets.last_mut() {
        last.2 = true;
    }
    packets
}

async fn wait_live_event(
    events: &mut mpsc::UnboundedReceiver<DataChannelMessage>,
    label: &str,
) -> Value {
    timeout(Duration::from_secs(45), async {
        loop {
            let message = events.recv().await.expect("data channel closed");
            let value: Value = serde_json::from_slice(&message.data).expect("event json");
            if value["type"] == label {
                return value;
            }
        }
    })
    .await
    .unwrap_or_else(|_| panic!("timed out waiting for {label}"))
}

#[tokio::test]
#[ignore = "requires a running decision service and UC_DECISION_TEST_H264 fixture"]
async fn test_live_valen_decision_over_webrtc_gateway() {
    let endpoint = env::var("UC_MEDIA_DECISION_URL")
        .unwrap_or_else(|_| "http://127.0.0.1:8088/v1/decide".to_owned());
    let fixture_path =
        env::var("UC_DECISION_TEST_H264").expect("set UC_DECISION_TEST_H264 to an H.264 GOP file");
    let fixture = fs::read(&fixture_path).expect("read H.264 fixture");

    let agent = HttpDecisionAgent::new(DecisionAgentConfig {
        endpoint,
        request_timeout: Duration::from_secs(45),
        max_gop_bytes: 8 * 1024 * 1024,
    })
    .expect("build decision agent");
    let gateway = MediaGateway::new(MediaGatewayConfig::default(), Arc::new(agent));
    let listener = TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind gateway");
    let addr = listener.local_addr().expect("gateway address");
    let server_gateway = gateway.clone();
    let server_task = tokio::spawn(async move {
        let _ = uc_media::http::serve(listener, server_gateway, MediaHttpConfig::default()).await;
    });

    let mut engine = MediaEngine::default();
    engine.register_default_codecs().expect("codecs");
    let mut registry = Registry::new();
    registry = register_default_interceptors(registry, &mut engine).expect("interceptors");
    let api = APIBuilder::new()
        .with_media_engine(engine)
        .with_interceptor_registry(registry)
        .build();
    let peer = Arc::new(
        api.new_peer_connection(RTCConfiguration::default())
            .await
            .expect("client peer connection"),
    );
    let video_track = Arc::new(TrackLocalStaticRTP::new(
        RTCRtpCodecCapability {
            mime_type: MIME_TYPE_H264.to_owned(),
            clock_rate: 90_000,
            ..Default::default()
        },
        "live-video".to_owned(),
        "live-client".to_owned(),
    ));
    let transceiver = peer
        .add_transceiver_from_track(
            Arc::clone(&video_track) as Arc<dyn TrackLocal + Send + Sync>,
            Some(RTCRtpTransceiverInit {
                direction: RTCRtpTransceiverDirection::Sendonly,
                send_encodings: Vec::new(),
            }),
        )
        .await
        .expect("add video transceiver");
    let sender = transceiver.sender().await;
    tokio::spawn(async move {
        let mut buffer = [0u8; 1500];
        while sender.read(&mut buffer).await.is_ok() {}
    });

    let data_channel = peer
        .create_data_channel(
            "",
            Some(RTCDataChannelInit {
                negotiated: Some(0),
                ordered: Some(true),
                ..Default::default()
            }),
        )
        .await
        .expect("data channel");
    let (events_tx, mut events_rx) = mpsc::unbounded_channel::<DataChannelMessage>();
    data_channel.on_message(Box::new(move |message: DataChannelMessage| {
        let events_tx = events_tx.clone();
        Box::pin(async move {
            let _ = events_tx.send(message);
        })
    }));
    let (open_tx, mut open_rx) = mpsc::channel::<()>(1);
    data_channel.on_open(Box::new(move || {
        Box::pin(async move {
            let _ = open_tx.send(()).await;
        })
    }));

    let offer = peer.create_offer(None).await.expect("offer");
    let mut gather = peer.gathering_complete_promise().await;
    peer.set_local_description(offer)
        .await
        .expect("local offer");
    let _ = gather.recv().await;
    let offer_sdp = peer
        .local_description()
        .await
        .expect("local description")
        .sdp;
    let signal_body = json!({
        "session": {"type": "skydive", "context": "live-valen-test"},
        "transport": {"type": "webrtc", "sdp": offer_sdp, "dcid": 0, "instant_connect": true}
    })
    .to_string();
    let answer_bytes = post_signal(addr, signal_body.as_bytes())
        .await
        .expect("gateway negotiation");
    let answer: Value = serde_json::from_slice(&answer_bytes).expect("answer JSON");
    let session_id = answer["session"]["id"]
        .as_str()
        .expect("session id")
        .to_owned();
    let answer_sdp = answer["transport"]["sdp"]
        .as_str()
        .expect("answer sdp")
        .to_owned();
    peer.set_remote_description(RTCSessionDescription::answer(answer_sdp).expect("answer desc"))
        .await
        .expect("set answer");
    timeout(Duration::from_secs(20), open_rx.recv())
        .await
        .expect("data channel open timeout")
        .expect("data channel opened");

    let created = wait_live_event(&mut events_rx, "session.created").await;
    assert_eq!(created["session"]["id"], session_id.as_str());

    let instruction = json!({
        "type": "input.text.append",
        "event_id": "live-webrtc-e1",
        "submission_id": "live-webrtc-sub1",
        "source": "typed",
        "text": "Click on the Appearance button"
    })
    .to_string();
    data_channel
        .send_text(instruction)
        .await
        .expect("send instruction");
    let accepted = wait_live_event(&mut events_rx, "input.accepted").await;
    assert_eq!(accepted["client_event_id"], "live-webrtc-e1");

    let capture_ms = 1_800_000_123_000u64;
    let timing_nal = encode_stime_nal(capture_ms, 77);
    let rtp_timestamp = 90_123u32;
    for (sequence, payload, marker) in packetize_access_unit(&fixture, &timing_nal) {
        video_track
            .write_rtp(&client_rtp_packet(sequence, rtp_timestamp, payload, marker))
            .await
            .expect("send RTP packet");
    }

    let commands = wait_live_event(&mut events_rx, "computer.commands").await;
    assert_eq!(commands["batch_seq"], 0, "{commands}");
    let updates = commands["updates"].as_array().expect("updates");
    assert_eq!(updates.len(), 4, "{commands}");
    assert_eq!(updates[1]["command"]["type"], "computer.move");
    assert!(updates[1]["command"]["x"]["absolute"].as_i64().unwrap() > 0);
    assert!(updates[1]["command"]["y"]["absolute"].as_i64().unwrap() > 0);
    assert_eq!(updates[3]["command"]["type"], "computer.click");
    assert_eq!(updates[0]["input_video_capture_ntp_ms"], capture_ms);
    assert_eq!(updates[3]["input_video_capture_ntp_ms"], capture_ms);

    data_channel
        .send_text(
            json!({
                "type": "computer.command.results",
                "event_id": "live-webrtc-e2",
                "held_modifiers": [],
                "results": [
                    {"command_id": updates[0]["command_id"], "status": "succeeded"},
                    {"command_id": updates[2]["command_id"], "status": "succeeded"}
                ]
            })
            .to_string(),
        )
        .await
        .expect("send results");
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let snapshot = gateway
            .session_snapshot(&session_id)
            .expect("session snapshot");
        if snapshot.stats.results_succeeded == 2 {
            assert_eq!(snapshot.stats.commands_issued, 2);
            assert!(snapshot.media.video_packets_in > 0);
            break;
        }
        assert!(Instant::now() < deadline, "results were not accepted");
        tokio::time::sleep(Duration::from_millis(30)).await;
    }

    let _ = timeout(Duration::from_secs(5), peer.close()).await;
    gateway.shutdown().await;
    server_task.abort();
}
