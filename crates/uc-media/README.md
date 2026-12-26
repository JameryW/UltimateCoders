# `uc-media` — Realtime Media Gateway (Skydive-shaped full duplex)

The Gateway's `uc-media` crate adds a realtime media plane beside the existing
gRPC control plane. It implements the interaction shape popularised by OpenAI's
Skydive: **one WebRTC session continuously carries audio, video and an ordered
JSON data channel in both directions**. Speech/instructions, frame-linked
commands and environment results travel over the data channel while microphone
audio and screen/camera video keep flowing; a new instruction invalidates
earlier frame context.

The default backend is deterministic and self-contained, so the full WebRTC
path can be exercised without external model credentials or media files. A
real inference orchestrator plugs in through the `CommandAgent` trait.

## Architecture

```text
          Client (browser / desktop / Python)
             │   RTP audio (Opus) + RTP video (H.264 + STIME SEI)
             │   ordered SCTP data channel (JSON text events)
             ▼
   POST /realtime/sd  ──►  HTTP signaling (auth, CORS, 1 MiB limit)
                                │ SDP offer
                                ▼
                       MediaGateway (uc-media)
                       ├─ session table + bounded slots
                       ├─ RTCPeerConnection (webrtc-rs)
                       │   ├─ audio track: receive → echo track
                       │   ├─ video track: receive → H.264 access-unit assembly
                       │   │                  → STIME parse → echo track
                       │   └─ data channel: ordered writer / inbound reader
                       ├─ SessionCore: receipts, commands, results, safety
                       ├─ FrameIndex: last 64 frame stamps + generation
                       └─ CommandAgent
                            ├─ LoopbackAgent (default local demo)
                            ├─ NoopAgent
                            └─ HttpDecisionAgent ── HTTP ──► Valen-CUA-Preview
                                           (GOP buffer + 20 ms poller)   (4-bit NF4, 3.1 GiB VRAM)
```

The media path and data path are independent tasks over the same peer
connection. Inbound audio and video are forwarded on matching local tracks by
`SessionRuntime` in `crates/uc-media/src/webrtc.rs` (encoded RTP is rewritten
with the outbound SSRC/payload type and otherwise passed through unchanged;
there is no transcoding). This gives both directions active at once:
client → gateway audio/video, gateway → client echoed audio/video, and JSON
events in both directions on the data channel.

### Modules

| Module | Responsibility |
| --- | --- |
| `crates/uc-media/src/protocol.rs` | Strict JSON, `SignalRequest`/`SignalAnswer`, client/peer events, command stream validation, outbound JSON builders |
| `crates/uc-media/src/frame_timing.rs` | STIME v3 SEI encode/decode, H.264 RTP depacketisation + Annex-B access-unit assembly (single NAL, STAP-A, FU-A), bounded `FrameIndex` |
| `crates/uc-media/src/agent.rs` | `CommandAgent` boundary, `NoopAgent`, deterministic `LoopbackAgent` |
| `crates/uc-media/src/decision.rs` | `HttpDecisionAgent`: instruction-triggered model calls, IDR/SPS/PPS GOP buffering, allowlisted command validation, asynchronous result queue |
| `crates/uc-media/src/core.rs` | Transport-independent `SessionCore` state machine |
| `crates/uc-media/src/webrtc.rs` | `MediaGateway`, session slots, RTCPeerConnection, tracks, data channel, stats |
| `crates/uc-media/src/http.rs` | Axum signaling/status router, bearer auth, CORS, 1 MiB body limit |

## HTTP API

The media listener is controlled by `UC_MEDIA_ADDR` (default `[::]:50052`).
It starts alongside the gRPC server on `:50051`; a media bind failure logs a
warning and leaves the gRPC gateway running.

### `POST /realtime/sd`

Request body (max 1 MiB):

```json
{
  "session": {
    "type": "skydive",
    "context": "optional provider metadata",
    "frame_telemetry": true
  },
  "transport": {
    "type": "webrtc",
    "sdp": "v=0\r\n... offer SDP with m=application ...",
    "dcid": 0,
    "instant_connect": true
  }
}
```

* `session.type` must be `"skydive"`. Other session fields are opaque metadata
  and are never logged; do not put credentials there.
* The SDP offer must include an `m=application` data-channel section.
* `dcid` is optional. When present it must be an integer `0..=65534` and the
  gateway creates the negotiated ordered data channel with that id (label is
  empty). When absent, the client's in-band data channel arrives through the
  peer connection's `datachannel` event.
* `instant_connect` is accepted as an optional boolean compatibility field.
* Signaling is non-trickle: the gateway gathers ICE candidates before
  returning the answer. TURN credentials are server-side configuration, never
  part of the response.

Success is **HTTP 201**:

```json
{
  "session": { "id": "0f1e..." },
  "transport": { "type": "webrtc", "sdp": "v=0\r\n... answer SDP ..." }
}
```

Errors use `{ "error": { "code": "...", "message": "..." } }` with 400 for
malformed/unsupported offers, 401 for missing/invalid bearer auth, 413 for an
oversized body, 503 when all session slots are occupied, 504 for negotiation
timeout, and 500 for internal transport failures (details are logged
server-side only).

### `GET /realtime/health`

Unauthenticated liveness payload:
`{ "status": "ok", "transport": "webrtc", "sessions": N, "max_sessions": M }`.

### `GET /realtime/sessions`

Authenticated list of active-session snapshots, newest first:
`{ "sessions": [ ... ] }`. Each row uses the same schema as the single-session
snapshot below. The Dashboard's realtime studio polls this route through the
Dashboard API to render live sessions and packet/command counters.

### `GET /realtime/sessions/{id}`

Authenticated read-only snapshot: state (`awaiting_channel`, `active`,
`closed`), peer connection state, instruction version, frame generation/index
size, last capture timestamp, pending result count, safety state, command
batch sequence, protocol counters and media packet/byte counters. When the
session has been removed the route returns 404.

### `DELETE /realtime/sessions/{id}`

Authenticated operator close. Returns 202 with `{ "session": { "id": "...",
"closing": true } }`, or 404 for an unknown session. The active data channel
receives `session.closed` with reason `server_closed` before teardown.

### Authentication and CORS

When `UC_DASHBOARD_TOKEN` is non-empty, every route except
`GET /realtime/health` requires `Authorization: Bearer <token>` (constant-time
comparison). An empty/unset token leaves the endpoint open, matching the
existing gRPC gateway fallback for local development.

CORS reuses `UC_CORS_MODE=dev` (allow any origin) or `UC_CORS_ORIGINS`
(comma-separated allowlist). Allowed methods are GET, POST, DELETE, OPTIONS;
allowed headers include `Authorization` and `Content-Type`.

## Data-channel protocol

All data-channel messages are UTF-8 JSON **text**; binary messages are
rejected with a protocol error. Inbound events are limited to 65,536 bytes.
Duplicate object keys, non-finite numbers, unknown event types and invalid
identifiers fail closed: the gateway emits an `error` event and
`session.closed` (`reason: "protocol_error"`) and tears the session down.

### Session lifecycle

1. After negotiation the peer connection ICE/DTLS handshake completes.
2. When the ordered data channel opens, the gateway sends
   `{ "type": "session.created", "session": { "id": "<HTTP session id>",
   "state_revision": 0 } }` once.
3. Events flow until `session.close` (client-initiated, reason
   `client_closed`), an operator/server close (`server_closed`), expiry
   (`expired`), or a protocol violation (`protocol_error`).
4. On a close schedule, outbound events drain for 150 ms before the peer
   connection closes and the session is removed from the gateway table.

### Client → gateway events

| Event | Required fields | Notes |
| --- | --- | --- |
| `input.text.append` | `event_id`, `source: "typed"`, `text` | Non-blank instruction ≤ 8,192 UTF-16 code units; optional `submission_id` |
| `computer.command.results` | `event_id`, `results[]` | Each result: `command_id`, `status` ∈ `succeeded`/`failed`/`skipped`, optional `code`; `timestamp` is numeric and only allowed on `succeeded`; optional `held_modifiers` must be empty |
| `tool.result.submit` | `event_id`, `call_id`, `status: "failed"`, `output` | Unknown tool calls fail closed |
| `session.close` | `event_id` | Ends the session and closes the peer connection after draining |
| `telemetry.report` | `event_id`, `records[]` | Records must be objects; counted, never logged |

Every accepted instruction receives a receipt:

```json
{
  "type": "input.accepted",
  "delivery": "inference_transport",
  "client_event_id": "<input event_id>",
  "submission_id": "<echoed when supplied>"
}
```

### Gateway → client events

Commands are emitted in monotonic `computer.commands` batches:

```json
{
  "type": "computer.commands",
  "batch_seq": 0,
  "updates": [
    {
      "op": "begin",
      "command_id": "loopback-1",
      "command_type": "computer.label",
      "input_video_capture_ntp_ms": 1800000000500
    },
    {
      "op": "ready",
      "command_id": "loopback-1",
      "command_type": "computer.label",
      "command": { "type": "computer.label", "text": "Loopback: show loopback" },
      "input_video_capture_ntp_ms": 1800000000500
    }
  ]
}
```

`batch_seq` starts at 0 and increments by one per batch. A batch holds at
most 128 updates; larger agent outputs are split into consecutive batches.
Streamed commands start with `begin`, may carry `delta` updates (`field:
"text"`/`"points"`) and finish with `ready` or `cancelled`. A `ready` update
for a non-terminal command must reference a valid frame timestamp (directly or
inherited from `begin`); `computer.stop`/`computer.hangup` are terminal and
may omit it. Completed or cancelled command ids can never be reused, preview
text is capped at 8,192 UTF-16 units and ink point previews at 4,096 points.
`ValidatedUpdate::to_json` in `crates/uc-media/src/protocol.rs` is the single
wire serializer.

Additional control events:

* `computer.safety.started { check_id }`: cancels unfinished previews, then
  suspends command output. Overlapping checks fail closed.
* `computer.safety.finished { check_id, outcome }`: only the matching id with
  `outcome: "allowed"` resumes commands; any other finish fails the session.
* `error { error: { code, message, client_event_id? } }`: protocol error
  details (never raw payloads).
* `session.closed { reason }`: `client_closed`, `server_closed`,
  `protocol_error` or `expired`.

### Frame-linked commands (STIME v3)

Video frames may carry an H.264 SEI NAL with Skydive's STIME v3 payload:

* SEI `payloadType=5`, `payloadSize=40`
* UUID `768bb58b6d65473fa68d5354494d4503`, followed by NTP seconds, NTP
  fraction, elapsed microseconds and the `1 << 63` version marker
* RBSP emulation-prevention bytes are removed before parsing

`H264RtpDepacketizer` extracts timing from single-NAL packets, STAP-A
aggregates and FU-A fragments. Accepted stamps (positive, `< 2^53`,
monotonic) enter the bounded `FrameIndex` (64 recent stamps). The agent sees
only the stamp/generation metadata, never pixels. An accepted instruction
**invalidates the frame index and increments its generation**, so commands
emitted for the new instruction must reference a frame captured after it.
The `input_video_capture_ntp_ms` on `begin`/`ready` is the exact
`capture_ms` decoded from that frame's SEI.

### Built-in agent and integration boundary

`CommandAgent` exposes synchronous callbacks `on_instruction`, `on_frame`,
`on_video_frame` (with the reconstructed Annex-B H.264 access unit),
`on_result` and `forget_session`, plus an asynchronous `poll(session_id)`.
The callback results and polled results are `AgentDirective` values
(`CommandUpdates`, `BeginSafety`, `FinishSafety`), which `SessionCore`
validates and serialises. An agent never writes to the data channel directly,
so it cannot bypass limits, frame-reference rules or safety gating.
`LoopbackAgent` holds the latest instruction pending until the first eligible
post-instruction frame arrives, then emits one `computer.label` command whose
text is `"Loopback: <instruction>"` (truncated to the 8,192 UTF-16-unit limit)
and whose frame reference is that frame's stamp. `NoopAgent` accepts
instructions and results silently.

`HttpDecisionAgent` is the production inference path. It watches
`on_video_frame` for the instruction-triggered post-invalidation frame, keeps
an IDR-anchored GOP with remembered SPS/PPS parameter sets, sends one
`POST /v1/decide` request with the instruction and H.264 Annex-B bytes, and
queues the safe command updates. `SessionRuntime` polls active agents every
20 ms and injects the returned directives through
`SessionCore::apply_agent_directives`; model latency therefore never blocks
the WebRTC media/data tasks.

### Valen decision model integration (Hugging Face)

The integrated decision model is
[`Valen-Team/Valen-CUA-Preview`](https://huggingface.co/Valen-Team/Valen-CUA-Preview),
the newest 4B-class decision/grounding model from the Open Skydive team
(`valen-cua-preview-v2`, Apache-2.0, pinned revision
`44124ee8bf33e12fd371d4e1bb77e0a3680d48ff`). It is trained for intent
judgement, GUI target grounding and action review in a Skydive-shaped
full-duplex session.

#### Why this checkpoint for this machine

Measured on the target machine: Intel i5-14450HX, 16 GB RAM and an NVIDIA
GeForce RTX 4060 Laptop GPU with 8 GB VRAM (7.8 GiB usable), CUDA 13.0.

| Candidate | Footprint | Fit / trade-off |
| --- | --- | --- |
| **Valen-CUA-Preview 4B (chosen)** | 9.11 GB BF16 checkpoint; **3.08 GiB VRAM allocated** in 4-bit NF4 | CUA-specific newest model; 4-bit leaves ~4.6 GiB VRAM headroom. Cold load 28–44 s; steady decision round trip **0.7–1.2 s** at 1024–1280 px on this machine |
| Valen-Decision-1.5-4B-GGUF (Q8_0 + vision) | 5.44 GiB files | Fits 8 GB, but official custom GGUF runtime 0.2.0 ships Linux x86-64 only; not chosen on this Windows host |
| Valen-Decision-1.5-2B / 0.8B | 4.45 GB / 1.72 GB BF16 | Fit without quantization but lower Decision Index (2B 61.89 text / 70.54 vision; 0.8B 54.71 / 58.84) and not CUA-specialised |
| Valen-Decision-1.5-9B / 27B | 9B/27B class | Exceed 8 GB VRAM and cannot be run at useful precision on this laptop; not selected |

The snapshot is stored locally at `D:\huggingface\Valen-CUA-Preview` and both
safetensors shards were checked against the model manifest SHA-256 values.

#### Runtime and measured results

`scripts/run-decision-service.ps1` reuses the workstation's Python 3.12
runtime that already provides CUDA torch 2.13.0+cu130, transformers 5.14.1,
accelerate, bitsandbytes 0.50.0, PyAV 18.0.0 and Pillow 12.3.0. On other
machines install those packages and pass `-Python`/`UC_DECISION_PYTHON`.
`quantization=auto` chooses 4-bit NF4 when GPU VRAM ≤ 10.5 GiB and native
bfloat16 otherwise. Only one inference runs at a time so sessions share the
GPU with bounded latency.

```powershell
# Terminal 1 — loads Valen-CUA-Preview into ~3.1 GiB VRAM, listens on :8088
pwsh scripts/run-decision-service.ps1 -Port 8088 -Quantization 4bit

# Terminal 2 — gateway uses the decision agent instead of LoopbackAgent
$env:UC_MEDIA_AGENT = "decision"
$env:UC_MEDIA_DECISION_URL = "http://127.0.0.1:8088/v1/decide"
cargo run -p uc-grpc-server
```

Measured on this machine with the synthetic 1280×720 settings screenshot in
our live validation (input resized to 1024 px):

| Request | Result | Steady latency |
| --- | --- | --- |
| `Click on the Appearance button` | `click`, intent `new_instruction` (98.6%), grounded pixel ≈ (110, 223), target confidence 0.59 | 0.72–0.85 s |
| `点击 外观 按钮` | `click`, target confidence 0.53, same sidebar control | 0.73 s |
| `Click on the Save button` | `click`, grounded pixel ≈ (638, 653), target confidence 0.58 | 0.72 s |
| `Click on the nonexistent quantum flux capacitor button` | display-only fallback label (`low target confidence (1%); click not issued`) | 0.82 s |
| `The weather is nice today.` | display-only label, intent `background` (95.97%) | 0.85 s |
| `暂停一下，等我确认` | display-only label, intent `pause` (99.15%) | 0.70 s |
| Raw H.264 Annex-B GOP (no image_base64) | decoded by PyAV, `click` to Appearance pixel (111, 223) | 0.81 s |

The service runs one synthetic-image warm-up inference before `/health`
reports ready, so the first user request already runs at steady latency
(without warm-up, the first inference after load takes ≈4–5 s). Health
exposes `load_seconds`, `warmup_seconds`, `vram_allocated_gib`, `device`,
`quantization` and model identifier.

#### Decision service HTTP contract

`python/ultimate_agents/realtime/decision_server.py` is a stdlib HTTP service
with no web-framework dependency:

* `GET /health` → `{status, loaded, model, device, quantization, vram_allocated_gib, ...}`
* `POST /v1/decide` with
  `{session_id, instruction, frame: {image_base64 | h264_annexb_base64, capture_ms?}}`
  → `{decision_id, model, action, intent, confidence, target, pixel, fallback_reason, commands, latency_ms, image, usage}`.

For H.264 the service decodes the complete Annex-B GOP with PyAV and uses the
last picture. The model receives one user message containing the instruction
text and the screenshot plus a shared-state question set: a five-way
`task_intent` choice (`new_instruction`, `correction`, `pause`, `stop`,
`background`) and, for click instructions, a `target_bbox` grounding question.
Coordinates are normalized by the model and converted back against the
original decoded frame size before becoming `computer.move` absolute pixels.

The pure policy lives in `python/ultimate_agents/realtime/decision_policy.py`
(`extract_click_target`, `build_questions`, `build_decision`). A click is
emitted only when all of these hold:

1. the typed instruction is an explicit English/Chinese click/tap/select
   phrase (not "press"/"open"/a general task),
2. model intent is `new_instruction` or `correction` with confidence ≥ 0.15,
3. the grounding bbox is valid and its confidence ≥ 0.25.

Otherwise the service emits a display-only `computer.label` such as
`"Decision: background (96%)"` or
`"Decision: low target confidence (1%); click not issued"`.
`HttpDecisionAgent` additionally allowlists only `computer.move`,
`computer.click` (left/right) and `computer.label`, rejecting any other
model-proposed command before it enters the session core.

#### Frame pipeline and scheduling

1. RTP H.264 payloads (single NAL, STAP-A, FU-A) are assembled per timestamp
   into Annex-B access units on marker/timestamp boundaries.
2. STIME SEI is decoded from the assembled unit; `SessionCore` records the
   frame stamp and calls `on_frame` + `on_video_frame` with pixel bytes.
3. `HttpDecisionAgent` updates the session GOP buffer. A decodable buffer
   needs SPS/PPS plus an IDR; the gateway sends an immediate PLI on video
   track start and repeats every 2 s to keep keyframes available. A new
   instruction invalidates the STIME frame context, so only a later frame can
   trigger the call; at most one request per instruction is made.
4. A response that arrives after a newer instruction is discarded. Queued
   commands are drained by the 20 ms poller and validated by `SessionCore`
   (single ordered batch sequence, frame reference, limits) before becoming
   `computer.commands` events.
5. Model HTTP failures or timeouts log a warning and emit no command; the
   WebRTC session stays alive and a new instruction can try again.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `UC_MEDIA_ADDR` | `[::]:50052` | Media HTTP/WebRTC signaling listen address; bind failure degrades to gRPC-only with a warning |
| `UC_MEDIA_DISABLED` | unset | `1`/`true`/`yes`/`on` disables the media listener |
| `UC_MEDIA_AGENT` | `loopback` | `decision`/`valen`/`model` enables `HttpDecisionAgent`; `noop`/`silent`/`none` selects the silent agent; anything else selects loopback |
| `UC_MEDIA_DECISION_URL` | `http://127.0.0.1:8088/v1/decide` | Local Valen decision service endpoint used when the decision agent is selected |
| `UC_MEDIA_DECISION_TIMEOUT_MS` | `20000` | Per-request model timeout; minimum 100 ms |
| `UC_MEDIA_DECISION_MAX_GOP_BYTES` | `8388608` | Maximum H.264 GOP bytes buffered/sent per instruction; minimum 1024 |
| `UC_MEDIA_MAX_SESSIONS` | `64` | Bounded active session slots; zero/invalid values fall back to 64; excess offers get 503 |
| `UC_MEDIA_ICE_SERVERS` | empty | Comma/semicolon-separated STUN/TURN URLs; empty = host candidates only |
| `UC_MEDIA_ICE_USERNAME` | empty | TURN username for the configured URLs |
| `UC_MEDIA_ICE_CREDENTIAL` | empty | TURN credential for the configured URLs |
| `UC_DASHBOARD_TOKEN` | empty | Bearer token for media routes (health remains open); also used by the gRPC auth interceptor |
| `UC_CORS_MODE` | unset | `dev` allows any origin for media signaling |
| `UC_CORS_ORIGINS` | empty | Comma-separated production origin allowlist |

Decision service process environment (read by
`python/ultimate_agents/realtime/decision_server.py` and its CLI flags):

| Variable | Default | Meaning |
| --- | --- | --- |
| `UC_DECISION_MODEL_PATH` | unset | Local snapshot directory (this machine: `D:\huggingface\Valen-CUA-Preview`); overrides `UC_DECISION_MODEL_ID` |
| `UC_DECISION_MODEL_ID` | `Valen-Team/Valen-CUA-Preview` | Hugging Face model id when no local path is set |
| `UC_DECISION_MODEL_REVISION` | `44124ee8bf33e12fd371d4e1bb77e0a3680d48ff` | Pinned Hugging Face revision; prevents silent weight drift |
| `UC_DECISION_QUANTIZATION` | `auto` | `auto` (≤10.5 GiB VRAM → 4-bit), `4bit`, `8bit` or `none` |
| `UC_DECISION_MAX_IMAGE_EDGE` | `1024` | Screenshot longest-edge bound; 1024 px gives 0.7–0.85 s steady inference on the RTX 4060 (1280 px gives ≈1.1–1.2 s) |
| `UC_DECISION_MIN_CLICK_CONFIDENCE` | `0.25` | Grounding confidence required to emit a click |
| `UC_DECISION_MIN_INTENT_CONFIDENCE` | `0.15` | Intent confidence required to emit a click |
| `UC_DECISION_PORT` / `UC_DECISION_HOST` | `8088` / `127.0.0.1` | Local listen address for the model service |
| `UC_DECISION_DEVICE` | auto (`cuda:0` when available) | Device for `quantization=none` |
| `UC_DECISION_PYTHON` | auto-detect | Interpreter used by `scripts/run-decision-service.ps1` |

Negotiation timeout is 15 seconds, after which the peer connection is closed
and HTTP 504 is returned. For NAT deployments configure a TURN server; the
gateway allocates relay candidates server-side.

### Container deployment

`docker/Dockerfile.grpc` exposes ports 50051 and 50052, and
`docker/docker-compose.yml` / `docker/docker-compose.gateway.yml` publish
`50052:50052` and pass the media environment variables through.

## Security and invariants

* No SDP, signaling body, token, or event payload is logged. Logs carry
  session ids and generic error categories; status responses expose only
  counters and state.
* Signaling body ≤ 1 MiB; data events ≤ 64 KiB; instructions ≤ 8,192 UTF-16
  units; command batches ≤ 128 updates; 64 recent frames; 65,536 completed
  commands per session; 128 concurrent pending previews.
* Result, command id and batch sequence validation is transactional and fails
  closed: invalid events never partially consume state before closing.
* Strict JSON rejects duplicate keys and non-finite numbers before typed
  decoding.
* Command results are accepted only for ready, still-pending commands; a
  second result for the same command is a protocol error.
* Safety checks gate command output; finishing with anything other than
  `"allowed"` closes the session rather than silently resuming.

## Verification

```bash
cargo test -p uc-media --lib
cargo test -p uc-media --test webrtc_e2e
cargo test -p uc-grpc-server media_boot
.venv/Scripts/python.exe -m pytest tests/python/test_realtime_decision_policy.py -q -o addopts=""
```

The end-to-end tests use a real in-process `webrtc-rs` peer to POST an SDP
offer over HTTP, open negotiated and in-band data channels, send concurrent
RTP audio + H.264 STIME video in both directions, receive
`session.created`/`input.accepted`/`computer.commands`, report a command
result, verify snapshot counters, and close the session cleanly. A third case
offers audio/video as send-only transceivers (the Skydive desktop profile) and
still drives the data-channel command flow.

The ignored live test drives `HttpDecisionAgent` + `SessionCore` against the
running Valen service with a real H.264 GOP fixture; a second ignored case
`test_live_valen_decision_over_webrtc_gateway` runs the entire chain — a
`webrtc-rs` client, gateway H.264 FU-A/STAP reassembly with STIME SEI,
`HttpDecisionAgent`, the real Python/Valen service, validated
`computer.commands`, results and snapshot counters — through a real WebRTC
session:

```powershell
$env:UC_DECISION_TEST_H264 = (Resolve-Path '.tmp/test_settings.h264').Path
cargo test -p uc-media --test live_decision_service -- --ignored --nocapture
```

On this workstation both live cases pass together in ≈2.0 s, and direct HTTP
checks against `http://127.0.0.1:8088/v1/decide` verified both `image_base64`
and `h264_annexb_base64` inputs, Chinese/English click grounding,
missing-target fallback and background/pause classification. The running
service logged 0.68–1.12 s model latency for the live WebRTC request.

## Current scope

* The media bridge echoes inbound encoded RTP back on the matching local track
  and records counters/STIME. It does not transcode, decode/encode audio or
  video, or mix multiple participants into one stream; those are codec/MCU
  stages that can sit behind the same `SessionRuntime` media path.
* The Valen decision service handles typed instructions (voice transcripts
  can be sent by an ASR front end); the decision model is not an ASR or
  planner. General non-click tasks produce safe display labels unless a
  planner is added to emit richer commands. Raw screenshots and frames are
  processed in memory and not persisted by the service.
* H.264 decoding uses Annex-B GOPs anchored at an IDR with SPS/PPS. WebRTC
  clients that split parameter sets or require SDP `sprop-parameter-sets`
  replay should send in-band parameter sets; the gateway requests keyframes
  via PLI immediately and every 2 s.
* `CommandAgent` is an in-process pluggable boundary; the Python decision
  service is reached over local HTTP by `HttpDecisionAgent`.
* Sessions and counters are intentionally in-memory and single-gateway scoped;
  there is no media recording, persistence, or cross-gateway session handoff.
