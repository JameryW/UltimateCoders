//! End-to-end WebRTC test: a real webrtc-rs peer negotiates over HTTP
//! `POST /realtime/sd` with the gateway, carries simultaneous audio + video +
//! ordered data in both directions, drives a frame-linked loopback command and
//! shuts down cleanly.

use std::error::Error;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::{Duration, Instant};

use bytes::Bytes;
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::mpsc;
use tokio::time::timeout;
use uc_media::{encode_stime_nal, MediaGateway, MediaGatewayConfig, MediaHttpConfig};
use webrtc::api::interceptor_registry::register_default_interceptors;
use webrtc::api::media_engine::{MediaEngine, MIME_TYPE_H264, MIME_TYPE_OPUS};
use webrtc::api::APIBuilder;
use webrtc::data_channel::data_channel_init::RTCDataChannelInit;
use webrtc::data_channel::data_channel_message::DataChannelMessage;
use webrtc::data_channel::RTCDataChannel;
use webrtc::interceptor::registry::Registry;
use webrtc::peer_connection::configuration::RTCConfiguration;
use webrtc::peer_connection::sdp::session_description::RTCSessionDescription;
use webrtc::peer_connection::RTCPeerConnection;
use webrtc::rtp::header::Header;
use webrtc::rtp::packet::Packet;
use webrtc::rtp_transceiver::rtp_codec::{RTCRtpCodecCapability, RTPCodecType};
use webrtc::rtp_transceiver::rtp_transceiver_direction::RTCRtpTransceiverDirection;
use webrtc::rtp_transceiver::RTCRtpTransceiverInit;
use webrtc::track::track_local::track_local_static_rtp::TrackLocalStaticRTP;
use webrtc::track::track_local::{TrackLocal, TrackLocalWriter};

const WAIT: Duration = Duration::from_secs(20);
const FRAME_ONE: u64 = 1_800_000_000_000;
const FRAME_TWO: u64 = 1_800_000_000_500;
const FRAME_THREE: u64 = 1_800_000_001_000;
const AUDIO_PAYLOAD: &[u8] = &[0xF8, 0xFF, 0xFE, 0x11, 0x22, 0x33];

struct ClientMedia {
    peer: Arc<RTCPeerConnection>,
    audio_track: Arc<TrackLocalStaticRTP>,
    video_track: Arc<TrackLocalStaticRTP>,
    data_channel: Arc<RTCDataChannel>,
    data_channel_events: mpsc::UnboundedReceiver<DataChannelMessage>,
    channel_open: mpsc::Receiver<()>,
    media_events: mpsc::UnboundedReceiver<(bool, Vec<u8>)>,
}

fn client_rtp_packet(seq: u16, timestamp: u32, payload: Vec<u8>) -> Packet {
    Packet {
        header: Header {
            version: 2,
            padding: false,
            extension: false,
            marker: true,
            payload_type: 0,
            sequence_number: seq,
            timestamp,
            ssrc: 0x1234_5678,
            ..Default::default()
        },
        payload: Bytes::from(payload),
    }
}

async fn build_client(
    negotiated_channel_id: Option<u16>,
    send_only: bool,
) -> Result<(ClientMedia, String), Box<dyn Error>> {
    let mut engine = MediaEngine::default();
    engine.register_default_codecs()?;
    let mut registry = Registry::new();
    registry = register_default_interceptors(registry, &mut engine)?;
    let api = APIBuilder::new()
        .with_media_engine(engine)
        .with_interceptor_registry(registry)
        .build();
    let peer = Arc::new(
        api.new_peer_connection(RTCConfiguration {
            ice_servers: Vec::new(),
            ..Default::default()
        })
        .await?,
    );

    let audio_track = Arc::new(TrackLocalStaticRTP::new(
        RTCRtpCodecCapability {
            mime_type: MIME_TYPE_OPUS.to_owned(),
            clock_rate: 48_000,
            channels: 2,
            ..Default::default()
        },
        "client-audio".to_owned(),
        "e2e-client".to_owned(),
    ));
    let video_track = Arc::new(TrackLocalStaticRTP::new(
        RTCRtpCodecCapability {
            mime_type: MIME_TYPE_H264.to_owned(),
            clock_rate: 90_000,
            ..Default::default()
        },
        "client-video".to_owned(),
        "e2e-client".to_owned(),
    ));
    for track in [
        Arc::clone(&audio_track) as Arc<dyn TrackLocal + Send + Sync>,
        Arc::clone(&video_track) as Arc<dyn TrackLocal + Send + Sync>,
    ] {
        let sender = if send_only {
            // The Skydive desktop profile offers audio/video as send-only
            // transceivers and receives results on the data channel.
            let transceiver = peer
                .add_transceiver_from_track(
                    track,
                    Some(RTCRtpTransceiverInit {
                        direction: RTCRtpTransceiverDirection::Sendonly,
                        send_encodings: Vec::new(),
                    }),
                )
                .await?;
            transceiver.sender().await
        } else {
            peer.add_track(track).await?
        };
        tokio::spawn(async move {
            let mut buffer = [0u8; 1500];
            while sender.read(&mut buffer).await.is_ok() {}
        });
    }

    let (media_tx, media_events) = mpsc::unbounded_channel::<(bool, Vec<u8>)>();
    peer.on_track(Box::new(move |track, _receiver, _transceiver| {
        let media_tx = media_tx.clone();
        Box::pin(async move {
            let is_audio = track.kind() == RTPCodecType::Audio;
            tokio::spawn(async move {
                while let Ok((packet, _)) = track.read_rtp().await {
                    if media_tx.send((is_audio, packet.payload.to_vec())).is_err() {
                        break;
                    }
                }
            });
        })
    }));

    let (channel_tx, data_channel_events) = mpsc::unbounded_channel::<DataChannelMessage>();
    let data_channel = peer
        .create_data_channel(
            "",
            Some(RTCDataChannelInit {
                negotiated: negotiated_channel_id,
                ordered: Some(true),
                ..Default::default()
            }),
        )
        .await?;
    let (open_tx, open_rx) = mpsc::channel::<()>(1);
    data_channel.on_open(Box::new(move || {
        Box::pin(async move {
            let _ = open_tx.send(()).await;
        })
    }));
    data_channel.on_message(Box::new(move |message: DataChannelMessage| {
        let channel_tx = channel_tx.clone();
        Box::pin(async move {
            let _ = channel_tx.send(message);
        })
    }));

    let offer = peer.create_offer(None).await?;
    let mut gather_complete = peer.gathering_complete_promise().await;
    peer.set_local_description(offer).await?;
    let _ = gather_complete.recv().await;
    let offer_sdp = peer
        .local_description()
        .await
        .ok_or("missing client local description")?
        .sdp;
    let _ = open_rx;
    Ok((
        ClientMedia {
            peer,
            audio_track,
            video_track,
            data_channel,
            data_channel_events,
            channel_open: open_rx,
            media_events,
        },
        offer_sdp,
    ))
}

async fn http_request(
    addr: SocketAddr,
    method: &str,
    path: &str,
    body: Option<&[u8]>,
    token: Option<&str>,
) -> Result<(u16, Vec<u8>), Box<dyn Error>> {
    let body = body.unwrap_or(&[]);
    let mut stream = TcpStream::connect(addr).await?;
    let mut request = format!(
        "{method} {path} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\nContent-Length: {}\r\n",
        body.len()
    );
    if method == "POST" {
        request.push_str("Content-Type: application/json\r\n");
    }
    if let Some(token) = token {
        request.push_str(&format!("Authorization: Bearer {token}\r\n"));
    }
    request.push_str("\r\n");
    stream.write_all(request.as_bytes()).await?;
    stream.write_all(body).await?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).await?;
    let split = raw
        .windows(4)
        .position(|window| window == b"\r\n\r\n")
        .ok_or("malformed HTTP response")?;
    let header = std::str::from_utf8(&raw[..split])?;
    let status = header
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .ok_or("missing HTTP status")?
        .parse::<u16>()?;
    let headers_lower = header.to_ascii_lowercase();
    let mut body_bytes = raw[split + 4..].to_vec();
    if headers_lower.contains("transfer-encoding: chunked") {
        body_bytes = decode_chunked(&body_bytes)?;
    }
    Ok((status, body_bytes))
}

fn decode_chunked(mut data: &[u8]) -> Result<Vec<u8>, Box<dyn Error>> {
    let mut decoded = Vec::new();
    loop {
        let line_end = data
            .windows(2)
            .position(|window| window == b"\r\n")
            .ok_or("malformed chunk header")?;
        let line = std::str::from_utf8(&data[..line_end])?;
        let size = usize::from_str_radix(line.split(';').next().unwrap_or("").trim(), 16)?;
        data = &data[line_end + 2..];
        if size == 0 {
            break;
        }
        if data.len() < size + 2 {
            return Err("truncated HTTP chunk".into());
        }
        decoded.extend_from_slice(&data[..size]);
        data = &data[size + 2..];
    }
    Ok(decoded)
}

async fn negotiate(
    client: &mut ClientMedia,
    addr: SocketAddr,
    offer_sdp: String,
    data_channel_id: Option<u16>,
) -> Result<String, Box<dyn Error>> {
    let mut transport = json!({
        "type": "webrtc",
        "sdp": offer_sdp,
        "instant_connect": true
    });
    if let Some(id) = data_channel_id {
        transport["dcid"] = json!(id);
    }
    let body = json!({
        "session": {
            "type": "skydive",
            "context": "e2e-test",
            "frame_telemetry": true
        },
        "transport": transport
    })
    .to_string();
    let (status, raw) =
        http_request(addr, "POST", "/realtime/sd", Some(body.as_bytes()), None).await?;
    if status != 201 {
        return Err(format!(
            "negotiation failed with HTTP {status}: {}",
            String::from_utf8_lossy(&raw)
        )
        .into());
    }
    let answer: Value = serde_json::from_slice(&raw)?;
    let session_id = answer["session"]["id"]
        .as_str()
        .ok_or("missing session id")?
        .to_owned();
    assert_eq!(answer["transport"]["type"], "webrtc");
    let answer_sdp = answer["transport"]["sdp"]
        .as_str()
        .ok_or("missing answer SDP")?
        .to_owned();
    assert!(!answer_sdp.trim().is_empty());
    client
        .peer
        .set_remote_description(RTCSessionDescription::answer(answer_sdp)?)
        .await?;
    Ok(session_id)
}

async fn wait_event(
    events: &mut mpsc::UnboundedReceiver<DataChannelMessage>,
    predicate: impl Fn(&Value) -> bool,
    label: &str,
) -> Result<Value, Box<dyn Error>> {
    timeout(WAIT, async {
        loop {
            let message = events
                .recv()
                .await
                .ok_or_else(|| format!("data channel closed before {label}"))?;
            assert!(message.is_string, "expected text event for {label}");
            let value: Value = serde_json::from_slice(&message.data)
                .map_err(|error| format!("invalid JSON event: {error}"))?;
            if predicate(&value) {
                return Ok::<Value, Box<dyn Error>>(value);
            }
        }
    })
    .await
    .map_err(|_| format!("timed out waiting for {label}"))?
}

async fn send_audio(client: &ClientMedia, seq: u16, timestamp: u32) -> Result<(), Box<dyn Error>> {
    client
        .audio_track
        .write_rtp(&client_rtp_packet(seq, timestamp, AUDIO_PAYLOAD.to_vec()))
        .await?;
    Ok(())
}

async fn send_video(
    client: &ClientMedia,
    seq: u16,
    timestamp: u32,
    capture_ms: u64,
    elapsed_us: u64,
) -> Result<Vec<u8>, Box<dyn Error>> {
    let payload = encode_stime_nal(capture_ms, elapsed_us);
    client
        .video_track
        .write_rtp(&client_rtp_packet(seq, timestamp, payload.clone()))
        .await?;
    Ok(payload)
}

async fn wait_for_echo(
    media_events: &mut mpsc::UnboundedReceiver<(bool, Vec<u8>)>,
    audio_payload: &[u8],
    video_payload: &[u8],
) -> Result<(), Box<dyn Error>> {
    let mut heard_audio = false;
    let mut heard_video = false;
    let deadline = Instant::now() + WAIT;
    while !heard_audio || !heard_video {
        let remaining = deadline
            .checked_duration_since(Instant::now())
            .filter(|remaining| !remaining.is_zero())
            .ok_or("timed out waiting for echoed audio/video RTP")?;
        let Some((is_audio, payload)) = timeout(remaining, media_events.recv())
            .await
            .map_err(|_| "timed out waiting for echoed audio/video RTP")?
        else {
            return Err("media receiver closed before echo".into());
        };
        if is_audio {
            if payload == audio_payload {
                heard_audio = true;
            }
        } else if payload == video_payload {
            heard_video = true;
        }
    }
    Ok(())
}

async fn wait_for_session_snapshot(
    addr: SocketAddr,
    session_id: &str,
    predicate: impl Fn(&Value) -> bool,
) -> Result<Value, Box<dyn Error>> {
    let deadline = Instant::now() + WAIT;
    loop {
        let (status, raw) = http_request(
            addr,
            "GET",
            &format!("/realtime/sessions/{session_id}"),
            None,
            None,
        )
        .await?;
        if status == 200 {
            let body: Value = serde_json::from_slice(&raw)?;
            if predicate(&body) {
                return Ok(body);
            }
        }
        if Instant::now() >= deadline {
            return Err("timed out waiting for session snapshot condition".into());
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
}

async fn run_session_flow(
    negotiated_channel_id: Option<u16>,
    send_only: bool,
) -> Result<(), Box<dyn Error>> {
    let gateway = MediaGateway::with_loopback_agent(MediaGatewayConfig {
        negotiation_timeout: Duration::from_secs(10),
        ..Default::default()
    });
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let addr = listener.local_addr()?;
    let server_gateway = gateway.clone();
    let server_task = tokio::spawn(async move {
        let _ = uc_media::http::serve(listener, server_gateway, MediaHttpConfig::default()).await;
    });

    let (mut client, offer_sdp) = build_client(negotiated_channel_id, send_only).await?;
    let session_id = negotiate(&mut client, addr, offer_sdp, negotiated_channel_id).await?;
    timeout(WAIT, client.channel_open.recv())
        .await
        .map_err(|_| "timed out waiting for data channel open")?
        .ok_or("data channel open signal missing")?;

    let created = wait_event(
        &mut client.data_channel_events,
        |event| event["type"] == "session.created",
        "session.created",
    )
    .await?;
    assert_eq!(created["session"]["id"], session_id.as_str());

    // Baseline bidirectional media: send audio + STIME-tagged video (pre
    // instruction) and verify both come back on the same peer connection.
    send_audio(&client, 1, 1_000).await?;
    let pre_video = send_video(&client, 1, 3_000, FRAME_ONE, 10).await?;
    if !send_only {
        wait_for_echo(&mut client.media_events, AUDIO_PAYLOAD, &pre_video).await?;
    }

    // Typed instruction: receipt arrives with the original event/submission ids.
    let instruction = json!({
        "type": "input.text.append",
        "event_id": "e1",
        "submission_id": "s1",
        "source": "typed",
        "text": "show loopback"
    })
    .to_string();
    client.data_channel.send_text(instruction).await?;
    let accepted = wait_event(
        &mut client.data_channel_events,
        |event| event["type"] == "input.accepted",
        "input.accepted",
    )
    .await?;
    assert_eq!(accepted["client_event_id"], "e1");
    assert_eq!(accepted["submission_id"], "s1");
    assert_eq!(accepted["delivery"], "inference_transport");

    // New instruction invalidates earlier frame context; commands must refer
    // to a post-instruction frame, which carries a new STIME timestamp.
    send_audio(&client, 2, 2_000).await?;
    let post_video = send_video(&client, 2, 4_000, FRAME_TWO, 20).await?;
    if !send_only {
        wait_for_echo(&mut client.media_events, AUDIO_PAYLOAD, &post_video).await?;
    }

    let commands = wait_event(
        &mut client.data_channel_events,
        |event| event["type"] == "computer.commands",
        "computer.commands",
    )
    .await?;
    assert_eq!(commands["batch_seq"], 0);
    let updates = commands["updates"].as_array().ok_or("missing updates")?;
    assert_eq!(updates.len(), 2);
    assert_eq!(updates[0]["op"], "begin");
    assert_eq!(updates[1]["op"], "ready");
    let command_id = updates[0]["command_id"]
        .as_str()
        .ok_or("missing command id")?
        .to_owned();
    assert_eq!(updates[1]["command_id"], command_id.as_str());
    assert_eq!(updates[0]["input_video_capture_ntp_ms"], FRAME_TWO);
    assert_eq!(updates[1]["input_video_capture_ntp_ms"], FRAME_TWO);
    assert_eq!(updates[1]["command"]["type"], "computer.label");
    assert_eq!(updates[1]["command"]["text"], "Loopback: show loopback");

    // Report the environment result while more audio/video flows: the same
    // session remains full duplex after the command round trip.
    let result = json!({
        "type": "computer.command.results",
        "event_id": "e2",
        "held_modifiers": [],
        "results": [{
            "command_id": command_id,
            "status": "succeeded",
            "timestamp": 12.5
        }]
    })
    .to_string();
    client.data_channel.send_text(result).await?;
    send_audio(&client, 3, 3_000).await?;
    let third_video = send_video(&client, 3, 5_000, FRAME_THREE, 30).await?;
    if !send_only {
        wait_for_echo(&mut client.media_events, AUDIO_PAYLOAD, &third_video).await?;
    }

    let snapshot = wait_for_session_snapshot(addr, &session_id, |body| {
        body["session"]["stats"]["results_succeeded"] == 1
    })
    .await?;
    let session = &snapshot["session"];
    assert_eq!(session["state"], "active");
    assert_eq!(session["instruction_version"], 1);
    assert_eq!(session["last_frame_capture_ms"], FRAME_THREE);
    assert_eq!(session["stats"]["results_received"], 1);
    assert_eq!(session["stats"]["results_succeeded"], 1);
    assert_eq!(session["stats"]["commands_issued"], 1);
    assert_eq!(session["pending_results"], 0);
    assert!(session["media"]["audio_packets_in"].as_u64().unwrap_or(0) >= 3);
    assert!(session["media"]["video_packets_in"].as_u64().unwrap_or(0) >= 3);
    if !send_only {
        assert!(session["media"]["audio_packets_out"].as_u64().unwrap_or(0) >= 3);
        assert!(session["media"]["video_packets_out"].as_u64().unwrap_or(0) >= 3);
    }
    // Two client events so far: input.text.append and computer.command.results
    // (session.close is sent after this snapshot).
    assert!(session["media"]["data_messages_in"].as_u64().unwrap_or(0) >= 2);
    assert!(session["media"]["data_messages_out"].as_u64().unwrap_or(0) >= 2);
    assert_eq!(gateway.session_count(), 1);

    // Normal client shutdown produces session.closed and removes the session.
    let close = json!({"type": "session.close", "event_id": "e9"}).to_string();
    client.data_channel.send_text(close).await?;
    let closed = wait_event(
        &mut client.data_channel_events,
        |event| event["type"] == "session.closed",
        "session.closed",
    )
    .await?;
    assert_eq!(closed["reason"], "client_closed");

    let deadline = Instant::now() + WAIT;
    while gateway.session_count() != 0 && Instant::now() < deadline {
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert_eq!(gateway.session_count(), 0, "closed session must be removed");
    let (status, _) = http_request(
        addr,
        "GET",
        &format!("/realtime/sessions/{session_id}"),
        None,
        None,
    )
    .await?;
    assert_eq!(status, 404);

    let _ = timeout(Duration::from_secs(5), client.peer.close()).await;
    gateway.shutdown().await;
    server_task.abort();
    Ok(())
}

#[tokio::test]
async fn test_webrtc_full_duplex_audio_video_data_negotiated_channel() -> Result<(), Box<dyn Error>>
{
    run_session_flow(Some(0), false).await
}

#[tokio::test]
async fn test_webrtc_full_duplex_audio_video_data_in_band_channel() -> Result<(), Box<dyn Error>> {
    run_session_flow(None, false).await
}

#[tokio::test]
async fn test_webrtc_send_only_media_profile_still_accepts_audio_video_and_data(
) -> Result<(), Box<dyn Error>> {
    run_session_flow(Some(0), true).await
}
