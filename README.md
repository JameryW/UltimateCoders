# UltimateAgents

[English](README.md) | [简体中文](README.zh-CN.md)

[![Rust CI](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-rust.yml/badge.svg)](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-rust.yml)
[![Python CI](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-python.yml/badge.svg)](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-python.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](#license)

General-purpose distributed agent runtime with shared layered memory and hybrid retrieval across text, semantic, and AST indexes. Built for coding delivery, personal assistance, research and automation on one control plane.

The default Docker app uses the Web Dashboard, Rust Gateway, NATS, and Python Workers. The optional oh-my-pi (OMP) extension remains available through `run-omp.sh` for native terminal workflows. The Python Worker/Sandbox defaults to the [xAI Grok Build](https://github.com/xai-org/grok-build) coding agent (`grok`); Claude Code, Codex, OpenCode, oh-my-pi, MiMo Code, and the local harness are supported adapters. The three MiMo-backed adapters select MiMo V2.6 Flash; OMP alone has native DeepSeek Flash fallback. The Rust core handles indexing, search, memory, and scheduling, while a broadcast channel delivers live task events to Dashboard and API consumers.

**Live preview:** [agents.jameryw.dev](https://agents.jameryw.dev/) · **Operations dashboard:** [agents.jameryw.dev/#/dashboard](https://agents.jameryw.dev/#/dashboard). The product home is fully bilingual (Chinese default, persistent `中文 / EN` switch), with a real-screenshot tour, live runtime card and workflow replay; the operations dashboard is polished for readable dark/light command-center monitoring.

## Key Features

- **Multiple agent modes**: choose `coding` (default), `personal`, `research` or `automation` for a task. Agent kind shapes planning guidance, default instructions and prompt framing while the same Gateway, Workers, Memory and audit trail execute it. Coding remains the compatibility default.
- **DAG orchestration**: decompose natural-language tasks into observable nodes, dispatch each node when its dependencies complete, and stream lifecycle events.
- **Product home and operations dashboard**: the bilingual `/` page (Chinese default, `中文 / EN` switch, real screenshot tour with lightbox, live runtime card and replay) explains capabilities and the execution path; `/dashboard` and `#/dashboard` provide live operations in a readable `UA`-branded terminal shell built for both dark and light themes.
- **Optional OMP extension**: `run-omp.sh` provides native `/uc` commands and LLM-callable tools outside the default Docker app.
- **Distributed workers**: workers register through `WorkerService`, publish heartbeats and capabilities, and receive capability- and load-aware dispatch from the Gateway; NATS carries cross-process subtasks.
- **Rust core**: Engine, Task, Dashboard, and Worker services expose unified gRPC/gRPC-Web interfaces with task recovery, event broadcast, and in-memory fallback.
- **Realtime media gateway + decision model**: the Gateway's `uc-media` module negotiates Skydive-shaped WebRTC sessions (`POST /realtime/sd`, port `50052`) carrying full-duplex Opus audio, H.264 video with STIME frame timing, and an ordered JSON data channel. The integrated `Valen-Team/Valen-CUA-Preview` decision model (4-bit NF4, ~3.1 GiB VRAM on an RTX 4060 laptop GPU) grounds click targets from frames and emits validated frame-linked commands. The Dashboard's **Realtime decision studio** (`#/dashboard/realtime`, labelled 实时决策 in the Chinese console) provides live service telemetry, screenshot grounding overlay, guarded fallback labels, session monitoring and decision history; see [dashboard/README.md](dashboard/README.md) and [crates/uc-media/README.md](crates/uc-media/README.md).
- **Cross-repository hybrid retrieval**: one query can combine text, semantic, and AST retrieval across indexed Git repositories.
- **Layered memory**: short-term memory, long-term semantic memory, and structured metadata use TiKV, Qdrant, and PostgreSQL, with an in-memory fallback when dependencies are unavailable.
- **Inference infrastructure**: an optional MetaInfer backend provides model porting, kernel/runtime tools and trace analysis; fixed benchmarks, Oracle acceptance, iterative rollback and execution/adaptation graphs connect results to shared memory.
- **Flexible deployment**: run local OMP, a Docker Gateway, Docker Compose, or a multi-worker cluster; workers can use Grok Build, Claude Code, Codex, OpenCode, oh-my-pi, MiMo Code, or the local harness.

## Agent modes

Agent kind and execution adapter are separate choices: `coding`/`personal`/`research`/`automation` describe the user's outcome, while `grok-build`, `claude-code`, `codex` and the other harnesses describe how a Worker runs it.

| Agent kind | Outcome | Repository required | Built-in guardrail |
| --- | --- | --- | --- |
| `coding` | Plan, edit, verify and deliver code | yes | Existing worktree, test and merge contracts |
| `personal` | Plan, write, organize and act on personal goals | no | Does not edit repositories or take irreversible actions unless asked |
| `research` | Gather, compare and synthesize evidence | no | Separates facts from inference and states missing evidence |
| `automation` | Execute bounded workflows and tool actions | no | Confirms destructive or externally visible side effects |

In the Dashboard task composer, choose the mode next to the task description. Non-coding tasks can omit the project ID. The Orchestrator API accepts `agent_kind=...` (or `agent_config={"agent_kind": ...}`), and `GET /dashboard/api/agent-kinds` returns the catalogue. See [docs/architecture/agent-modes.md](docs/architecture/agent-modes.md) for the contract, propagation rules and current limits.

## Product Highlights

UltimateAgents turns terminal-based agents into an observable, schedulable execution platform:

| Capability | What it shows | User benefit |
| --- | --- | --- |
| Product dashboard home | Runtime Surface, product map, workflow, and use cases | Understand the product and enter a real execution path from one place |
| Product map | Command, Control, Execution, Knowledge, and Event layers | See how entry points, orchestration, workers, context, and results connect |
| DAG orchestration | Planners build the DAG; the Rust Gateway dispatches ready nodes | Break down, track, and recover complex work |
| Agent modes | `coding`, `personal`, `research`, `automation` profiles with shared execution | Use one platform for engineering and everyday agent work without forking the runtime |
| Unified control plane | Dashboard and gRPC TaskService share task state | Keep task state consistent across entry points |
| Distributed workers | Registration, capabilities, heartbeats, and load-aware scheduling | Scale execution capacity around model and tool capabilities |
| Search and memory | Text + Semantic + AST retrieval with TiKV/Qdrant/PostgreSQL memory | Give coding, personal, research and automation agents reusable context |
| Inference infrastructure | InfraAgent, MetaInfer tools, Benchmark/Oracle and adaptation graphs | Accept measured improvements and retain reusable engineering evidence |
| Reliable deployment | Rust Gateway, NATS, Docker, in-memory fallback, and task events | Move from a local workflow to a worker cluster without changing the product surface |

## Quick Start

### 1. Install prerequisites

- Rust 1.75+ (stable)
- Python 3.9+
- Bun (only for the optional OMP extension)
- [Grok Build CLI](https://docs.x.ai/build/overview) (default worker executor)
- Docker Compose (for the default app and its storage services)

Install Grok Build and provide an xAI API key for the default worker:

```bash
curl -fsSL https://x.ai/cli/install.sh | bash
export XAI_API_KEY=your-key
```

### 2. Start the local workflow

```bash
git clone https://github.com/JameryW/UltimateAgents.git
cd UltimateAgents
docker compose -f docker/docker-compose.yml -f docker/docker-compose.local.yml --profile app up --build
```

The Compose app starts the Gateway, Dashboard API and UI, NATS, storage, and Workers. The optional OMP extension can be started separately with `./run-omp.sh`.

The browser entry points are:

| Entry point | Use |
| --- | --- |
| `http://localhost:8081/` | Product home: capabilities and execution path |
| `http://localhost:8081/dashboard` or `http://localhost:8081/#/dashboard` | Operations dashboard: tasks, workers, events, scheduler, search, files, and metrics |

Optional OMP commands:

```text
/uc submit <description>    Submit a task
/uc status                  Show task status
/uc pause <task-id>         Pause a task
/uc resume <task-id>        Resume a task
/uc cancel <task-id>        Cancel a task
```

### 3. Start other modes

```bash
# Distributed cluster: NATS + gRPC + multiple workers + optional OMP
./run-cluster.sh --workers 2

# Standalone Gateway: in-memory fallback or external storage
./run-gateway.sh up

# Gateway + local storage containers
./run-gateway.sh up --docker
```

For build, test, configuration, and external Git deployment details, see [Building](#building), [Configuration](#configuration), and [Distributed Worker + External Git Deployment](#distributed-worker--external-git-deployment).

## Technical Architecture

The architecture separates task planning, execution authority, coding execution, and inference acceptance. The default Compose app runs the Dashboard UI/API, Rust Gateway, a Python planning coordinator, NATS, and a scalable Worker Pool. The native OMP extension is an optional entry point.

![UltimateAgents overview: Dashboard and optional OMP, Python planning and Rust control, distributed Workers, NATS and shared services](docs/screenshots/architecture-overview.svg)

[Full-size overview](docs/screenshots/architecture-overview.svg) · [Mobile view](docs/screenshots/architecture-overview-mobile.svg) · [Protocols and acceptance workflow](docs/architecture.md#system-architecture)

The three columns summarize entry points, planning/control, and distributed execution. Arrows summarize the task flow; dashed outlines mark optional integrations. The architecture reference shows the individual protocol routes and UC's inference acceptance workflow.

The default task path is **submit → plan the DAG → dispatch ready nodes → execute → report → release dependent nodes**. A governance plane records *why* the work exists and *under what authority* (submission identity, case, mandate, trigger source, human approvals); it adds no second scheduler — see [the governance guide](docs/governance/README.md). Python plans and routes domains; the Rust Gateway owns task controls and dispatch (`UC_GATEWAY_OWNS_DISPATCH=true` in Compose). Completing a node can release its dependents immediately, without waiting for an entire wave.

| Layer | Components | Responsibility |
| --- | --- | --- |
| Interaction | Web Dashboard, Dashboard API; optional native OMP | Browser gRPC-Web, REST/SSE, and terminal `/uc` entry points |
| Planning | Python coordinator; optional OMP planner | Decompose tasks, validate dependencies, route inference tasks, and preserve execution configuration |
| Control plane | Rust Gateway, TaskStore, WorkerRegistry | Task state, ready-node dispatch, capability/project/version gates, placement, controls and recovery |
| Governance | Policy/mandate, WorkCase, triggers, attention, approvals | Why work exists and under what authority: submit-once, case lifecycle, source dedup + resume, human-tier tool approvals, watchdog verdicts and gated proposals — beside the execution path, never replacing it |
| Execution | NATS JetStream, Python Workers, Sandbox/worktrees | Deliver execution envelopes and run coding adapters or inference workflows |
| Knowledge | Search + Memory | Combine Text, Semantic, and AST retrieval with TiKV, Qdrant, and PostgreSQL memory |
| Acceptance | BenchmarkRunner, Oracle, optimization workflow | Measure fixed workloads, reject/roll back candidates, and retain accepted evidence |
| Observability | Task events, WatchTask, Dashboard API/SSE | Live progress, ordered durable history, checkpoint/replay and metrics |

The durable-runtime design uses Graph → Node → Attempt identities, leases/fencing and commit-once results. The current Gateway still serves its TaskStore projection; PostgreSQL graph writes and graph-backed attempt operations require `UC_DATABASE_URL` plus `UC_GRAPH_SHADOW=on`. Default Compose configures PostgreSQL task persistence and NATS event history, but leaves graph shadow mode off. The inference **adaptation graph** records experiment provenance and evidence; it is distinct from the execution graph used for scheduling.

MetaInfer is an external execution backend. UC owns the assigned worktree, benchmark protection, Oracle policy, cancellation and acceptance; GPU allocation and specialized generation belong to the service. Local Ollama supplies model inference through compatible planning/coding adapters, while MetaInfer supplies specialized engineering tools. See [the architecture reference](docs/architecture.md) for boundaries and deployment modes.

## Inference Infrastructure (MetaInfer)

UltimateAgents keeps global planning, dispatch, worktree ownership and acceptance. The optional `InferenceInfraAgent` delegates specialized execution to an external MetaInfer service. Its tools live in `ultimate_agents.inference`; no MetaInfer source or GPU library is required in the UC Worker image.

| Operation | Execution backend | Purpose |
| --- | --- | --- |
| `port_model` | MetaInfer `port-model` | Port a model into the assigned framework worktree |
| `optimize_kernel` | MetaInfer `evolve-kernel` | Generate and evaluate kernel candidates |
| `optimize_runtime` | MetaInfer `gen-infer-framework` by default | Generate a purpose-built runtime; existing-framework optimization requires a suitable `upstream_type` plugin |
| `analyze_trace` | MetaInfer `sglang-trace-analyze` | Collect runtime analysis and evidence |
| `benchmark` | UC `BenchmarkRunner` | Measure a fixed workload locally without a MetaInfer service |

Set the service URL on the planner and eligible workers, or in `docker/.env` for Compose:

```dotenv
UC_METAINFER_URL=http://metainfer-host:8765
UC_METAINFER_REVISION=b3f6505a11ab704ee1cfb68e9c1b2c13c95ac890
UC_METAINFER_BACKEND_ID=metainfer-gpu-a
```

Mutating MetaInfer work requires the UC service contract (`uc-metainfer/1`):
the service must advertise the pinned revision, a stable backend identity,
workspace probes and all-writer quiescence evidence. The stock upstream server
at the pinned commit does not expose that contract, so UC refuses mutating
requests until a compatible companion/extension is deployed. Read-only schema
probes may still be used for capability discovery.

The [contained service extension](docs/metainfer-contained-service.md) supplies
workspace probes and durable cgroup stop receipts through local Linux OCI jobs.
It runs separately from UC and preserves the pinned upstream source. Its CPU
job image needs additional GPU/model configuration. The explicit native Ollama
profile attests actual GPU/runtime/model identity inside an owned container;
the default CPU deployment returns HTTP 503 for hardware identity.

Workers advertise local `inference_benchmark` without MetaInfer. Remote tasks require `inference_infra` plus the operation capability confirmed by live plugin probes; heartbeat refresh withdraws unhealthy capabilities. Automatic routing requires inference context and engineering intent, and explicit agent choices take priority.

Submit `agent_config.inference_task` through the Dashboard submit API or Python Orchestrator, or select the `metainfer` adapter in a workflow step. Service tasks need actual plugin parameters; optimization and local measurement also require benchmark configuration. Prose does not supply model paths or GPU availability. Optional `UC_INFERENCE_TASK_JSON` provides defaults for natural-language routing.

The optimization workflow measures a baseline, requests a candidate, compiles/benchmarks/profiles it, and uses the shared Oracle to check correctness, performance and memory/error limits. It keeps improvements and restores rejected candidates before the next iteration. Protect the benchmark harness with `protected_paths`; use an explicit argv `apply_command` when generated output must be imported from the service workspace.

UC and MetaInfer must share the assigned worktree at the same absolute path. Mutating tasks require an exclusive real Git worktree. PostgreSQL runtime records preserve remote-job identity, checkpoints and terminal outbox; uncertain submission or termination quarantines the workspace. UC commits accepted edits before merge and retains failed delivery for recovery. Atomic manifests and integrity-checked artifacts are available through authenticated Dashboard API routes. See [reliability verification](docs/metainfer-reliability-verification.md).

Validation snapshot (2026-09-30): the production Docker app now runs locally. Real Ollama distributed coding, GPU chat benchmarking with an immutable Oracle, storage, task controls and recovery were exercised. External MetaInfer optimization remains unconfigured. See the [local deployment verification report](docs/local-deployment-verification.md) for evidence, reproducible commands and limitations.

Validation update (2026-10-09): the pinned stock MetaInfer server is running locally in WSL; its UI and plugin discovery work, but the UC contract endpoint returns 404, so mutating jobs remain blocked. Real NATS-to-HTTP SSE measurements passed for three clients with 300 events each: maximum 6.394ms in steady traffic and 55.712ms in burst traffic, with no loss or duplicates. These localhost measurements exclude browser rendering and cross-host transport. See [live verification and reproduction](docs/live-feedback-and-metainfer-verification.md).

Validation update (2026-10-11): the separately deployed extension passed real
Podman containment, detached-writer recovery, HTTP task create/cancel, and
cross-UID workspace checks. Unsafe host metadata reads are rejected. Complete
MetaInfer/GPU optimization, Oracle acceptance and artifact delivery remain open.

Validation update (2026-10-12): the explicit Ollama GPU profile passed actual
CUDA/Triton cases, native coding tools, independent code assertions, active-writer
cache recovery and the HTTP GPU deployment gate. Full optimization and cross-host
artifact acceptance remain open. See [deployment and profile configuration](docs/metainfer-contained-service.md).

See [the inference infrastructure guide](docs/inference-infra.md) for a complete task example, live-schema requirements, benchmark output, Oracle policy and deployment/cancellation limits.

## Product Preview

**Live preview:** [https://agents.jameryw.dev/](https://agents.jameryw.dev/) · **Operations dashboard:** [https://agents.jameryw.dev/#/dashboard](https://agents.jameryw.dev/#/dashboard). The legacy `uc.jameryw.dev` host permanently redirects (308, preserving path, query and request method) to the canonical `agents.jameryw.dev` domain.

The product home (`/`) is the bilingual, responsive entry point between understanding the runtime and operating it; the operations dashboard (`#/dashboard`) is the live monitoring and task-control surface.

### Product home

![UltimateAgents product home: interactive real-screenshot tour](docs/screenshots/product-overview-tour.png)

- **Live runtime surface** — the runtime card probes the Dashboard API before opening a gRPC-Web WatchTask stream, then reports Gateway health, version, observed tasks, event-stream state and snapshot age. It never claims a live connection on a static host.
- **Real product tour** — five captures from the running product: realtime click grounding, guarded label fallback, operator sign-in, unified sign-in error feedback and the command-center overview. The large stage and the **All screens** rail stay synchronized; arrows and the rail switch captures, and clicking the stage opens a full-size lightbox (`←`/`→` navigate, `Esc` closes, focus is trapped and restored).
- **Complete product story** — four agent modes (coding, personal, research, automation), six capability cards plus the realtime decision studio card, a five-layer architecture map, the execution loop, a live workflow-replay timeline, four use-case cards and a closing call to action.
- **Chinese and English** — Chinese is the default; the top-bar `中文 / EN` switch swaps every product-page string, including screenshot captions and runtime/replay states. The choice persists in `localStorage` (`uc_product_language`), updates the document title and `lang`, and pairs CJK sans headings with the original editorial serif for English. The switch stays visible outside the scrollable navigation on tablet and phone.
- **Readable, responsive editorial layout** — a 1240px shell, readable 11.5–16px supporting type, 46px action buttons, a 372px desktop tour rail that collapses to a horizontal strip at `≤1120px`, and a single-column hero below `1040px`. Cards, system map, workflow, replay and CTA are re-proportioned for the larger type; English and Chinese share the same layout contract.
- **Workflow replay on the home page** — recent runs are reconstructed from durable `subtask_progress` events by `GET /dashboard/api/workflows/replays` and can be scrubbed, played and paused without opening an operations view. The endpoint uses dashboard read authentication and falls back to the in-memory event log when JetStream history is unavailable.

Local development preview: `http://127.0.0.1:5173/` (Vite) or `http://localhost:8081/` (Docker Compose). Production: `https://agents.jameryw.dev/`.

### Operations dashboard

![UltimateAgents operations dashboard: optimized command-center overview](docs/screenshots/dashboard-overview.png)

The command center shows Gateway health, dispatch/queue state, the worker swarm, failure modes and the session log, plus deep-linkable views — `#/dashboard/tasks`, `#/dashboard/workers`, `#/dashboard/search`, `#/dashboard/memory`, `#/dashboard/logs`, `#/dashboard/inference` and `#/dashboard/realtime` — so any surface can be bookmarked or restored on reload.

The operations shell is polished for readability in both dark and light themes: a 60px header with the `UA` brand mark and 12.5px view tabs (the tab track scrolls cleanly on narrower desktops), 11.5–15px shared panel/rail/footer type, a 13.5px command bar, wider command and advisor rails, and a 1320px command-center board with 18px card titles and a 300px advisor column that fits a 1600×1000 viewport. The task composer uses a two-track form with 40px controls (single-column below 1340px), the Workers empty state is larger and clearer, and the realtime studio's telemetry/decision micro type was raised from 7–10px to 11–12px. Search, Memory, Logs, Inference, Attention, Approvals and Effect receipts use the same 12px-radius cards with 19px headings, 34–42px primary controls and centred dashed empty states. An explicit `暗色 / 亮色` switch sits in the topbar on every screen size; dark is the default on first visit regardless of OS preference, and the choice persists under `uc_dashboard_theme`. Tablet and phone layouts keep their compact touch shell while gaining a readable type scale, rounded cards, larger touch controls and wrapping notices.

![Optimized operations dashboard in the light theme](docs/screenshots/dashboard-overview-light.png)

### Authentication and default credentials

Task mutations fail closed. With no secret configured, the dashboard API rejects submit / pause / resume / flush / reconcile / scheduler-trigger requests with `503` instead of accepting anonymous work; read endpoints stay available for monitoring.

The browser signs in with a **username and password**. Configure the operator account explicitly with `DASHBOARD_USERNAME` + `DASHBOARD_PASSWORD`; for a full Gateway deployment also set the shared `UC_DASHBOARD_TOKEN` used by gRPC-Web and the media routes:

| Variable | Purpose |
| --- | --- |
| `DASHBOARD_USERNAME` | Login username for the single operator account. Defaults to `admin` when unset (`UC_DASHBOARD_USERNAME` is also accepted). |
| `DASHBOARD_PASSWORD` | Login password and legacy Dashboard-local Bearer secret. When empty, the login password falls back to `UC_DASHBOARD_TOKEN` so existing token-only deployments keep working with username `admin`. |
| `DASHBOARD_SESSION_TTL_SECONDS` | Lifetime of a signed browser session (default `43200` = 12 h, clamped to 5 min–7 days). |
| `DASHBOARD_SESSION_SECRET` | Optional dedicated HMAC key for session tokens; defaults to the login password. |
| `UC_DASHBOARD_TOKEN` | Shared token: gates the Rust gateway/governance/media routes and is handed to the browser as its gRPC-Web capability only after a successful login. |
| `UC_WORKER_TOKEN` | Optional separate Bearer credential for `WorkerService` registration/heartbeat; falls back to `UC_DASHBOARD_TOKEN` when unset. |

**Default login:** the username defaults to `admin`. There is no hard-coded password in the repository: the password is `DASHBOARD_PASSWORD` when set, otherwise the deployment's `UC_DASHBOARD_TOKEN`; when neither is configured the login gate stays closed. A local preview deployment uses its own `DASHBOARD_PASSWORD` (never reuse it in production). Production at `agents.jameryw.dev` currently uses its existing `UC_DASHBOARD_TOKEN` as the fallback password until a dedicated `DASHBOARD_PASSWORD` is configured.

`POST /dashboard/api/auth/login` verifies both factors (constant-time, generic failure response) and returns an HMAC-SHA256 signed `ucs1.…` access token with an expiry plus, when configured, the Gateway capability. The browser stores the signed session under `uc_dashboard_token` and the Gateway bearer under `uc_gateway_token`; Dashboard REST/SSE calls use the former and gRPC-Web calls use the latter. Passwords are never stored in the browser or embedded in session tokens. Logging out clears both capabilities; changing the username/password or signing secret invalidates outstanding sessions. `GET /dashboard/api/auth/status` tells the UI whether login is required and whether a presented token is valid.

Existing stateless clients keep working: present `DASHBOARD_PASSWORD` / `UC_DASHBOARD_TOKEN` as `Authorization: Bearer <secret>` or `?token=<secret>` (the SSE and download routes use the query form). Legacy browser sessions that stored only `uc_dashboard_token` remain valid until they expire or the operator logs out. The legacy precedence is unchanged: `DASHBOARD_PASSWORD` wins over `UC_DASHBOARD_TOKEN` for direct Dashboard bearer auth.

Localhost is **not** trusted implicitly: set `UC_DASHBOARD_TRUST_LOCALHOST=1` only for a single-user local deployment; the bypass is ignored for requests carrying `X-Forwarded-For`, `X-Real-IP`, `Forwarded`, or `X-Forwarded-Host`. `UC_DASHBOARD_ALLOW_OPEN_MUTATIONS=1` is an explicit, unsafe development escape hatch — never use it on a reachable host.

The browser submits tasks and drives the command center through **gRPC-Web** (`/ultimate_coders.TaskService/SubmitTask`), which the Python dashboard does not sit in front of. The Rust gateway enforces `UC_DASHBOARD_TOKEN` on the browser/governance services and `UC_WORKER_TOKEN` (or the dashboard token fallback) on `WorkerService`; the bundled compose file passes these credentials to the gateway and worker services and defaults CORS to the local dashboard origins instead of open dev mode.

> **Wire-protocol compatibility:** after the UltimateAgents rebrand, the Python distribution and import path are `ultimate-agents` / `ultimate_agents`, but the protobuf package and gRPC-Web URL prefix deliberately remain `ultimate_coders` (for example `/ultimate_coders.TaskService/SubmitTask` and the nginx location below) so updated browsers and backends keep talking to the deployed Rust Gateway. Do not rename that wire namespace without rebuilding and rolling the Gateway in lockstep.

On public hosts, restrict `UC_CORS_ORIGINS` to the real dashboard origin and keep a reverse proxy in front:

```nginx
# http { ... } — required for the map below on older nginx builds
map $http_authorization $uc_dashboard_authorized {
    default 0;
    "Bearer <secret>" 1;
}

location /ultimate_coders. {
    if ($uc_dashboard_authorized = 0) { return 401; }
    proxy_pass http://127.0.0.1:15051;
    # keep the existing proxy headers/timeouts here
}
```

Do not expose the gateway or NATS ports directly to the internet: the worker registration and subtask transports are designed for a trusted network (an SSH tunnel or a private network is the supported remote-worker path).

### Realtime media gateway and decision studio

The Rust gateway also serves a realtime media endpoint on `UC_MEDIA_ADDR` (default `[::]:50052`; published by the gateway Compose files). `POST /realtime/sd` accepts a `session.type = "skydive"` SDP offer plus `transport.type = "webrtc"` and returns HTTP 201 with a session id and SDP answer. One WebRTC peer connection then carries audio, video and an ordered JSON data channel in both directions. The default deterministic `LoopbackAgent` keeps local validation dependency-free; for real decisions start the local Valen-CUA-Preview service and set `UC_MEDIA_AGENT=decision`:

```powershell
# Terminal 1: loads Valen-CUA-Preview (4-bit NF4, ~3.1 GiB VRAM) on http://127.0.0.1:8088
pwsh scripts/run-decision-service.ps1 -Port 8088 -Quantization 4bit

# Terminal 2: gateway with the decision model wired to the realtime media session
$env:UC_MEDIA_AGENT = "decision"
$env:UC_MEDIA_DECISION_URL = "http://127.0.0.1:8088/v1/decide"
cargo run -p uc-grpc-server
```

The decision agent buffers an IDR-anchored H.264 GOP (with SPS/PPS), calls the local model service asynchronously with the typed instruction, narrows returned commands to the safe `computer.move`/`computer.click`/`computer.label` allowlist, and injects them through `SessionCore` with exact frame timestamps. Click instructions require an explicit click/tap/select phrase, actionable intent and grounding confidence ≥ 0.25; other instructions produce display-only labels. Model-backed warm decisions took 0.7–1.2 s on the project's RTX 4060 8 GB laptop GPU; model selection, HTTP contract and safety details are in [crates/uc-media/README.md](crates/uc-media/README.md).

The operations dashboard adds the **Realtime decision studio** at `#/dashboard/realtime` (or press `R`): it combines live Gateway/model telemetry, a screenshot overlay for bbox/click-point inspection, preset and typed Chinese/English instructions, explicit amber `computer.label` guard states, active WebRTC session monitoring and recent-decision history. The Vite app calls same-origin `GET /dashboard/api/realtime/overview`, `GET /dashboard/api/realtime/sessions` and `POST /dashboard/api/realtime/decide`, which the Dashboard API bridges to the two local services; if either service is offline the studio says so and disables sample decisions instead of fabricating data. See [dashboard/README.md](dashboard/README.md).

When `UC_DASHBOARD_TOKEN` is set, `/realtime/sd`, `/realtime/sessions`, `/realtime/sessions/{id}` and the session close route require `Authorization: Bearer <token>`; `/realtime/health` stays open for probes. Use `UC_MEDIA_ICE_SERVERS` (plus optional `UC_MEDIA_ICE_USERNAME` / `UC_MEDIA_ICE_CREDENTIAL`) for NAT traversal and `UC_MEDIA_DISABLED=true` to turn the listener off. Protocol details, limits and deployment notes are in [crates/uc-media/README.md](crates/uc-media/README.md).

### Product capabilities

![UltimateAgents product overview: agent modes, capabilities and architecture](docs/screenshots/product-overview-capabilities.png)

The product page presents DAG orchestration, capability-aware workers, hybrid retrieval with layered memory, dashboard-first control, event-driven recovery, local-to-cluster deployment and the realtime decision studio, followed by a five-layer architecture map from the web interface through the control, execution, knowledge and event planes.

### Product use cases

![UltimateAgents product overview: real work scenarios and call to action](docs/screenshots/product-overview-scenarios.png)

UltimateAgents targets cross-repository upgrades, parallel delivery, failure diagnosis and local-to-cluster expansion. The recurring benefits are reusable context, observable execution and scalable capacity — with deep-linkable operations views and cross-host ScaleWorkers dry-run where needed.

## Runtime and architecture

The product dashboard (Vite + React) is available at `http://localhost:8081/` in Docker and `http://localhost:5173/` in development. Its root route is the product overview; the operations dashboard is at `/dashboard` or `#/dashboard`. The overview includes a **workflow execution replay** player: recent runs are reconstructed from durable `subtask_progress` step events by `GET /dashboard/api/workflows/replays`, and each step can be scrubbed, played and paused without opening an operations view. The endpoint uses the same dashboard read authentication as the other REST routes and falls back to the in-memory event log when JetStream history is unavailable.

See [docs/architecture.md](docs/architecture.md) for the detailed architecture reference. The runtime can be read in five layers:

| Layer | Responsibility | Main interfaces |
| --- | --- | --- |
| Command | Dashboard UI/API and optional native OMP | gRPC-Web, REST/SSE, `/uc` |
| Control | Planning coordinator plus Rust task lifecycle, ready-node scheduling and persistence | Orchestrator, TaskService, TaskStore, execution envelopes |
| Execution | Capability-aware Workers, coding adapters and optional inference workflows | WorkerService, NATS JetStream, Sandbox/worktrees, MetaInfer HTTP |
| Knowledge | Repository indexing, hybrid search and layered memory | Text, Semantic, AST, TiKV, Qdrant, PostgreSQL |
| Events | Live progress, recovery and monitoring updates | TaskEvent, ordered EventStore, checkpoint/replay, SSE, WatchTask |


### Real-Time Event Flow

1. The planning coordinator publishes complete DAG/configuration snapshots; Workers publish partial results and progress over NATS. Partial reports cannot replace parent controls or execution configuration.
2. The Gateway applies state changes and records their events under the same TaskStore lock. Its broadcast channel feeds `WatchTask`; the Dashboard API independently consumes NATS for SSE and metrics.
3. The EventStore preserves recording order. Checkpoint/recovery waits for preceding writes, then replays the complete history; failed writes surface as recovery errors.
4. Compose uses `UC_EVENT_BACKEND=nats` for durable JetStream history. The in-memory backend and checkpoint snapshot cache are transient; durable history supports replay after restart.

### OMP Extension Internals

The UC Orchestrator extension (`packages/uc-orchestrator`) is an optional native terminal interface. It plans tasks and can claim unassigned nodes for local execution; task controls and execution ordering go through the Rust Gateway. Key components:

| Component | File | Role |
|-----------|------|------|
| **Extension entry** | `extension.ts` | Registers `/uc` command, shortcuts, message renderer, wires events → UI |
| **Orchestrator** | `orchestrator.ts` | Plan/validate DAG → upsert to Gateway → claim/execute/report → observe completion |
| **Scheduler** | `scheduler.ts` | DAG validation, file-conflict helpers and CircuitBreaker |
| **GrpcBridge** | `grpc-bridge.ts` | gRPC client for TaskService (submit, watch, control signals) |
| **MemoryBridge** | `memory-bridge.ts` | LLM-callable tool: `uc_memory` (read/write/search/delete) |
| **TaskBridge** | `task-bridge.ts` | LLM-callable tool: `uc_task` (submit/cancel/pause/resume/status) |
| **IndexBridge** | `index-bridge.ts` | LLM-callable tool: `uc_index` (index_repo/list_repos/get_state/remove_index) |
| **FileBridge** | `file-bridge.ts` | LLM-callable tool: `uc_file` (list_dir/get_file) |
| **WorkerBridge** | `worker-bridge.ts` | LLM-callable tool: `uc_worker` (list/status/scale/deregister) |
| **TaskStore** | `task-store.ts` | Local JSON UI projection cache; refreshed from Rust task state |
| **ControlSignals** | `control-signal-subscriber.ts` | gRPC stream for pause/resume/cancel from external sources |
| **Events** | `events.ts` | Typed event emitter decoupling orchestration ↔ UI |

Agent definition prompts (`agents/decomposer.md`, `supervisor.md`, `worker.md`) configure the LLM roles for task decomposition, subtask review, and code generation.

### Local Fallback (No NATS)

Storage fallback and execution fallback have separate contracts. A Gateway can serve its APIs with in-memory storage; this does not provide a coding executor. The executor selector allows local execution only for `read_only`/`local_safe` nodes with a configured local handler. Coding nodes require a capable executor and remain queued when transport/capacity is unavailable. The optional OMP claim loop can execute claimed nodes locally and report through the Gateway. A standalone Gateway without a planner or executor does not automatically decompose and complete coding tasks.

### NATS Worker

The same Python module has two deployment roles:

| Compose service | Mode | Responsibility |
| --- | --- | --- |
| `nats-worker` | Default coordinator mode | Subscribe to `uc.task.submit`, run Orchestrator planning/domain routing, and publish complete task snapshots; Compose delegates dispatch to Rust |
| `worker` | `--mode worker` | Register/heartbeat through WorkerService, consume JetStream execution envelopes, run Worker/Sandbox adapters, and publish partial results/events |

Workers advertise capabilities only when available and carry the Gateway's contract version. A mismatched worker is refused; missing capability, project scope or current-version capacity keeps the node pending. Planning-model configuration remains separate from coding-adapter selection.

The worker invokes `grok -p ... --output-format streaming-json` by default. Set
`UC_CODING_AGENT` to `opencode`, `oh-my-pi` (`omp` alias), or `mimo-code`
(`mimo` alias) to use one of the MiMo-backed CLIs. Each selects MiMo V2.6
Flash; only oh-my-pi enables its native DeepSeek V4 Flash fallback chain.
OpenCode and MiMo Code do not switch models on provider failures. These are
Worker adapters and do not replace the optional local OMP extension launched
by `run-omp.sh`. OpenCode uses a task-scoped HOME/XDG config and private
standalone server; V2 also merges project config found in the worktree or its
ancestors, which may override matching provider or permission values. The
worker logs a warning when it finds those config files. OMP fails closed for
empty or unrecognized explicit tool allowlists, limits MCP access to selected
servers when configured with `mcp__server__*`, and skips a server when it
cannot enforce an individual MCP-tool rule.

For a smaller local OpenAI-compatible model use `UC_CODING_AGENT=local-harness`,
or select `claude-code` / `codex` when a deployment uses those CLIs. The
orchestrator's task-planning model remains configured separately with
`UC_LLM_PROVIDER`, `UC_LLM_MODEL`, and related `UC_LLM_*` variables.

### Multi-Worker Distributed Architecture

Multiple worker processes execute independent ready nodes from one DAG:

- **Durable delivery**: Gateway-provisioned `UC_SUBTASKS` JetStream consumers acknowledge attempts and support redelivery. Delivery is not an exactly-once guarantee; execution envelopes carry graph/node/attempt IDs, idempotency keys, worker epochs and contract versions.
- **Placement**: capability, project scope and contract version are hard gates. Default affinity prefers recent file overlap; opt-in `UC_PLACEMENT_POLICY=capacity` ranks eligible dedicated workers by load/capacity. Shared delivery remains overflow.
- **Attempt safety**: the enabled PostgreSQL graph path claims/renews leases, fences expired attempts and commits a terminal result once; late results cannot replace a committed completion.
- **Conflict resolution**: file-overlap hints reduce collisions; opt-in external Git delivery uses isolated worktrees and merge-time arbitration, with Rust fenced authorization for the graph-backed merge barrier.
- **Event-driven scheduling**: accepted results release dependent nodes through the Gateway; pause/resume/cancel use the same control authority. Explicit review requires an opted-in `review` worker and a structured verdict; strict independent delivery is not guaranteed by shared overflow.

### Repository Structure

| Path | Purpose |
| --- | --- |
| `crates/` | Rust core, Engine API, gRPC services and PyO3 binding |
| `packages/uc-orchestrator/` | OMP extension, DAG orchestration, UC tools and terminal UI |
| `python/ultimate_agents/` | Python Engine facade, Worker/Sandbox, search, memory and FastAPI dashboard |
| `python/ultimate_agents/inference/` | MetaInfer adapter, InfraAgent routing, benchmarks, Oracle, optimization workflow and adaptation graphs |
| `dashboard/` | Vite + React product homepage and operations dashboard |
| `docker/` | Gateway, Worker, storage and compose configuration |
| `tests/python/` | Python unit tests |
| `run-omp.sh`, `run-cluster.sh`, `run-gateway.sh` | Local, clustered and standalone startup entry points |

## Building

### Rust

```bash
cargo check                    # Check all crates compile
cargo test                     # Run all tests (in-memory fallbacks)
cargo test -p uc-types         # Shared types + envelope unit tests (also in CI)
cargo test --features storage  # Run tests with real storage backends
cargo test --features indexing # Run tests with AST indexing enabled
cargo clippy --workspace       # Lint
cargo fmt --all -- --check     # Format check
```

The `uc-grpc-server` gateway enables the scheduler runtime by default, so
the standard launcher and Docker builds execute jobs declared in
`uc.scheduler.yaml`. The lower-level `uc-engine` library keeps scheduler
support feature-gated for consumers that do not need runtime scheduling.

### Python

```bash
python -m pip install -e ".[test]"
pytest tests/python/ -v        # Run Python tests
```

### UC Orchestrator

```bash
# Start OMP with UC extension (gRPC server starts by default)
./run-omp.sh

# Skip gRPC server
./run-omp.sh --no-server

# Ensure Python package is built first
./run-omp.sh --build

# Standalone: gateway runs in a container (in-memory/external-storage fallback)
./run-omp.sh --standalone
# Standalone + local storage containers
./run-omp.sh --standalone --docker

# Start distributed cluster instead
./run-cluster.sh
# Standalone cluster: container gateway + storage + host workers
./run-cluster.sh --standalone --workers 2
```

### Standalone Gateway (containerized)

```bash
# Gateway container only — in-memory fallback, or external storage via env
./run-gateway.sh up
# Gateway + local storage containers (TiKV/Qdrant/PG/NATS)
./run-gateway.sh up --docker
# Status / logs / stop
./run-gateway.sh status
./run-gateway.sh logs
./run-gateway.sh down [--docker]

# External storage (default mode, no --docker): point at remote backends,
# empty = in-memory fallback.
#   UC_TIKV_PD_ENDPOINTS=pd.example:2379 UC_QDRANT_URL=http://qdrant.example:6334 \
#     UC_PG_URL=postgresql://u:p@pg.example:5432/uc UC_NATS_URL=nats://nats.example:4222 \
#     ./run-gateway.sh up
```

### Docker Compose (storage backends)

```bash
# Build and start the complete local app against this checkout, including
# the React Dashboard UI and a writable Git workspace for workers.
docker compose -f docker/docker-compose.yml -f docker/docker-compose.local.yml --profile app up --build
# React UI: http://localhost:8081
# Dashboard API: http://localhost:8080/dashboard/

# Start all storage backends
docker compose -f docker/docker-compose.yml up -d

# Stop everything
docker compose -f docker/docker-compose.yml down

# Stop and remove volumes
docker compose -f docker/docker-compose.yml down -v
```

For external Git workers (`UC_REPO_URL` set), use only the base compose file:
their `/workspace` stays on the persistent `worker_workspace` volume. The
local override bind-mounts this checkout at `/workspace` for both Python
services and configures Git's `safe.directory` for that mount and its generated
worktrees on Docker Desktop. Do not combine it with external Git sync.

For a real coding task, start the configured LLM service before submitting.
With Ollama on the Docker host, `ollama serve` must be reachable at
`host.docker.internal:11434` from the workers, and `UC_OPENROUTER_MODEL`
must name an installed Ollama model when Codex uses the local provider.
The Gateway's storage health check does not test model generation.

### Distributed Worker + External Git Deployment

Workers can run containerized and sync code from an **external git remote**
(GitHub/GitLab), making the remote the unified source of truth across hosts.
This is **opt-in**: without `UC_REPO_URL` the legacy local-only workspace
mode is used.

**Configuration** (set on the `worker` / `nats-worker` services):

| Variable | Default | Description |
|----------|---------|-------------|
| `UC_REPO_URL` | _(empty)_ | External git remote URL. Empty = local-only workspace. |
| `UC_REPO_BASE_BRANCH` | `main` | Base branch workers branch off; the arbiter merges into it. |
| `UC_GIT_TOKEN` | _(empty)_ | PAT, injected via `GIT_ASKPASS` (never on the URL/args). |
| `UC_GIT_FETCH_ON_ACQUIRE` | `true` | `git fetch` before each worktree acquire. |
| `UC_GIT_PUSH_ON_RELEASE` | `false` | Push the `uc/subtask/<id>` branch on release. |
| `UC_GIT_MERGE_ARBITRATE` | _(env)_ | Orchestrator `MergeArbiter` merges subtask branches into `origin/main` and pushes. |

**Flow:**

1. Each worker clones `UC_REPO_URL` into a persistent volume on first start.
2. Each subtask runs in a git worktree branched off `origin/<base_branch>`.
3. On release, the worker pushes `uc/subtask/<id>` (workers never touch `main`).
4. The Orchestrator's `MergeArbiter` merges subtask branches into `origin/main`
   and pushes `main` (the only writer of `main`).

**Conflict model:** `DistributedConflictDetector` is an advisory in-process
scheduling hint, NOT a distributed lock. The authoritative cross-worker
conflict point is git merge-time (`MergeArbiter`).

**Cross-host scaling:** `docker compose --scale worker=N` scales workers on
the **same host** only (the gateway shells out to the local `docker.sock`).
True cross-host scaling requires docker swarm / a remote docker context /
per-host gateways (future work). The external-git design is already
cross-host-safe at the data level: each host runs its own compose and clones
from the same remote, and merge arbitration reconciles concurrent edits.

### DeepSeek Sandbox Environment (dsec)

`dsec` is a named sandbox environment whose coding agent is the official
DeepSeek Harness (`dsh --profile headless`, preinstalled in the worker
image). It is the same plugin-registry sandbox layer as every other agent —
`dsec` is simply the environment name that selects it everywhere
(`UC_CODING_AGENT=dsec`; `deepseek-harness` is the same adapter's canonical
name).

```bash
# One-time: credentials (git-ignored)
cp docker/.env.dsec.example docker/.env   # then set DEEPSEEK_API_KEY

# Boot diagnosis — dsh binary + headless profile + credentials, no API cost
./run-dsec.sh doctor

# Start the full stack with every worker on the DeepSeek harness
./run-dsec.sh up
# Dashboard: http://localhost:8081/dashboard
```

Programmatic use (embedding the sandbox without Docker):

```python
from ultimate_agents.agent.sandbox_dsec import dsec_sandbox_config, preflight_dsec
from ultimate_agents.agent.sandbox import SandboxManager

ok, message = preflight_dsec()          # (False, "<what to fix>") when not ready
manager = SandboxManager(dsec_sandbox_config(project_path="/repo"))
output = await manager.execute("Fix the failing test in main.rs")
```

`python -m ultimate_agents.agent.sandbox_dsec [--check] [--json]` prints the
same environment report the doctor uses. Credentials flow through the
sandbox's deny-by-default env allowlist (`DEEPSEEK_API_KEY`,
`DEEPSEEK_BASE_URL` reach the agent; host secrets do not). See
[docs/dsec-sandbox.md](docs/dsec-sandbox.md) for the full reference,
troubleshooting (credentials file shape, `DEEPSEEK_BASE_URL` gateways) and
the test map.

### Hy-Memory Cognitive Memory Backend

[Hy-Memory](https://github.com/Tencent-Hunyuan/Hy-Memory) (Tencent Hunyuan,
Apache-2.0, PyPI: `hy-memory`) is the **cognitive memory backend**: it
extracts facts and reusable experiences from coding agents' tool-call
trajectures automatically, and in the `coding` scene maintains a **code
version-evolution chain** (diff chain) — questions like "which implementation
survived in the end?" can be answered across sessions. It is **not a coding
agent** (there is no `UC_CODING_AGENT` value for it); every agent can use it.
It complements — not duplicates — the existing `ultimate_agents.memory`
layer: that one stores what agents *explicitly* write, Hy-Memory extracts
from traces *automatically* plus the version chain.

```bash
pip install "hy-memory==2.0.2"    # optional dependency; every entry point
                                  # degrades gracefully when it is missing
```

Configuration (OpenAI-compatible endpoints; DeepSeek + DashScope is the
recommended pairing):

```bash
export MEMORY_LLM_API_KEY="sk-..."       # required (or OPENAI_API_KEY)
export MEMORY_LLM_BASE_URL="https://api.deepseek.com"
export MEMORY_LLM_MODEL="deepseek-chat"

export MEMORY_EMBEDDER_API_KEY="sk-..."
export MEMORY_EMBEDDER_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"
export MEMORY_EMBEDDER_MODEL="text-embedding-v3"

export MEMORY_MODE="pro"                 # lite / pro / ultra
export MEMORY_DATA_DIR="/data/hy-memory"
```

In-process use:

```python
from ultimate_agents.agent.hy_memory import CodingMemory

mem = CodingMemory(user_id="jameryw",
                   workspace_id="github.com/JameryW/UltimateAgents",
                   branch="feat/hy-memory")
mem.remember(messages)                   # {"success": True, "fact_ids": [...], ...}
hits = mem.recall("which search-timeout implementation survived?")  # never raises
mem.close()
```

`python -m ultimate_agents.agent.hy_memory --check [--json]` prints the boot
report (package, version floor, endpoint presence, client construct-and-close
— no API cost; keys masked in JSON output).

With Docker, merge the override to forward `MEMORY_*` to every service and
persist memory in the `hymemory_data` volume. It pins **no agent**, so it
stacks with the dsec environment (DeepSeek doubles as the memory backend's
LLM provider):

```bash
cp docker/.env.hymemory.example docker/.env   # then set the two keys
docker compose \
  -f docker/docker-compose.yml \
  -f docker/docker-compose.hymemory.yml \
  --profile app up --build
```

When the SDK is installed, the sandbox MCP server also exposes
`recall_coding_memory` / `remember_coding_memory` (gated on both `mcp` and
`hy-memory` being importable). The three stdio MCP servers (engine/fs/lsp)
target the **mcp 1.x** Server API and are pinned as `mcp>=1,<2` (install the
optional extra with `pip install 'ultimate-agents[mcp]'`); mcp 2.x removed the
`Server.list_tools` decorators and changed the stdio contract, so it is
rejected with an actionable error. `MEMORY_*` variables reach agent subprocesses
through the same deny-by-default allowlist as `UC_*`. See
[docs/hy-memory.md](docs/hy-memory.md) for the full reference, the
troubleshooting table and the test map.

## CI

Twelve independent workflows are defined. Eleven run on pushes and pull requests targeting `main`; `metainfer-release-gate.yml` is manual-only. All but `ci-scripts.yml` and the manual gate are path-filtered, so they only run when one of the listed paths changes; the workflow files themselves are the source of truth:

| Workflow | Trigger paths | Checks |
|----------|--------------|--------|
| **Rust CI** (`ci-rust.yml`) | `crates/**`, `Cargo.toml`, `Cargo.lock`, `docker/docker-compose.yml` | check, clippy, fmt, test (uc-types), test (3 feature combos), postgres integration |
| **Python CI** (`ci-python.yml`) | `python/**`, `tests/**`, `pyproject.toml`, `dashboard/**`, `crates/uc-python/**`, `crates/uc-types/**`, `crates/uc-engine/**`, `crates/uc-grpc/**`, `Cargo.toml`, `Cargo.lock` | ruff lint, dashboard build, pytest (3.9 + 3.12) |
| **Dashboard CI** (`ci-dashboard.yml`) | `dashboard/**`, `crates/uc-grpc/proto/**`, `packages/uc-orchestrator/**`, `buf.gen.yaml`, `buf.yaml` | typecheck, build, `node test` (lib + SSR render) |
| **TypeScript CI** (`ci-typescript.yml`) | `packages/uc-orchestrator/**`, `vendor/oh-my-pi/packages/mnemopi/**`, `vendor/oh-my-pi/packages/coding-agent/**` | `bun test` for each package |
| **Scripts CI** (`ci-scripts.yml`) | *(no paths filter)* | spec-refs, tasks-refs, line-endings, async-task-hygiene, subprocess-timeouts, py39-compat, test-tempdirs, exception-swallow-reasons, ruff lint |
| **Trellis CI** (`ci-trellis.yml`) | `.trellis/scripts/**`, `tests/python/test_task_finish_fallback.py`, `tests/python/test_archive_repoints_refs.py` | framework-scripts tests |
| **Journal CI** (`ci-journal.yml`) | `.trellis/workspace/**`, `.trellis/scripts/add_session.py`, `scripts/check-journal-ledger.py`, `tests/python/test_check_journal_ledger.py` | journal-ledger check + tests |
| **Codex Issue-Flow CI** (`ci-codex-flow.yml`) | `.agents/skills/**`, `AGENTS.md`, `docs/agents/domain.md`, `docs/agents/issue-tracker.md`, `docs/agents/mattpocock-skills.md`, `docs/agents/triage-labels.md`, `docs/workflows/codex-issue-flow.md`, `scripts/check-codex-issue-flow.py` | issue-workflow wiring validation |
| **README CI Table CI** (`ci-readme-ci-table.yml`) | `README.md`, `README.zh-CN.md`, `.github/workflows/**`, `scripts/check-readme-ci-table.py`, `tests/python/test_check_readme_ci_table.py` | reconciles this table against the workflow YAML |
| **Workflow Inputs CI** (`ci-workflow-inputs.yml`) | `.github/workflows/**`, `scripts/check-workflow-inputs.py`, `tests/python/test_check_workflow_inputs.py` | checks that every file a workflow's `run:` steps name is covered by its `paths` |
| **Docs Numeric Pins CI** (`ci-docs-numeric-pins.yml`) | `README.md`, `README.zh-CN.md`, `docs/numeric-pins.yaml`, `docs/live-feedback-and-metainfer-verification.md`, `scripts/check-docs-numeric-pins.py`, `tests/python/test_check_docs_numeric_pins.py`, `.github/workflows/**` | hard-fails docs↔numeric-pin drift and undocumented README uplift `%` |
| **MetaInfer Release Gate** (`metainfer-release-gate.yml`) | *(no paths filter; manual dispatch only)* | pinned MetaInfer service contract, shared-workspace preflight and GPU identity evidence gate |

Every path-filtered workflow's own YAML file also matches its `paths` (named directly, or through `.github/workflows/**`), so editing a workflow re-runs it, and every workflow supports manual dispatch. The PostgreSQL-backed suite runs on every PR; storage integration tests only run on `main` pushes or manual dispatch (requires Docker Compose infra).

## Configuration

Configuration is loaded from environment variables with sensible defaults. No config file required for development.

| Variable | Default | Description |
|----------|---------|-------------|
| `UC_ENGINE_MODE` | `local` | Engine mode: `local` (PyO3 FFI) or `grpc` (remote) |
| `UC_GRPC_ADDR` | `[::]:50051` | gRPC server listen address |
| `UC_GRPC_ENDPOINT` | - | gRPC server endpoint (required for grpc mode) |
| `UC_TIKV_PD_ENDPOINTS` | `127.0.0.1:2379` | TiKV Placement Driver endpoints (comma-separated) |
| `UC_SHORT_TERM_BACKEND` | `auto` | Short-term memory backend: `auto` (TiKV, in-memory fallback reports degraded) or `memory` (deliberately in-memory; skips TiKV and reports healthy — the supported mode on platforms without a TiKV build, e.g. native Windows) |
| `UC_QDRANT_URL` | `http://127.0.0.1:6333` | Qdrant REST API URL |
| `UC_QDRANT_API_KEY` | - | Qdrant API key (optional) |
| `UC_POSTGRES_URL` | `postgresql://localhost:5432/ultimateagents` | PostgreSQL connection URL |
| `UC_NATS_URL` | `nats://127.0.0.1:4222` | NATS server URL |
| `UC_PROJECT_PATH` | - | Project path for sandbox execution |
| `UC_CODING_AGENT` | `grok-build` | Worker coding agent: `grok-build`/`grok`, `claude-code`, `codex`, `opencode`, `oh-my-pi`/`omp`, `mimo-code`/`mimo`, `deepseek-harness`, `dsec` (DeepSeek sandbox environment), or `local-harness` |
| `UC_METAINFER_URL` | _(empty)_ | Optional external MetaInfer service; enables inference capabilities and automatic domain routing |
| `UC_INFERENCE_TASK_JSON` | _(empty)_ | JSON `agent_config` defaults for inference experiments and natural-language routing |
| `UC_INFERENCE_ARTIFACT_DIR` | `.uc-inference-artifacts` beside the assigned repository | Native experiment artifact root; Compose sets `/artifacts/inference` on a persistent volume |
| `UC_DATABASE_URL` | PostgreSQL in Compose | Shared Gateway/coordinator/Worker/API runtime database |
| `UC_RUNTIME_STATE_DIR` | `.uc/runtime` | Local SQLite when no database URL is set; keep outside candidate worktrees |
| `UC_METAINFER_MAX_CONCURRENCY` | `1` | Shared concurrent-job limit for one backend |
| `UC_METAINFER_TASK_TYPES` | Default plugins | JSON operation-to-plugin map shared by probing and execution |
| `UC_METAINFER_REVISION` | _(empty)_ | Expected immutable MetaInfer service revision for mutating work |
| `UC_METAINFER_BACKEND_ID` | URL hash | Stable service identity shared by all workers and recovery tools |
| `UC_OUTBOX_RETENTION_SECONDS` | `604800` | How long delivered terminal outcomes remain before compact tombstoning |
| `XAI_API_KEY` | - | xAI API key for the default Grok Build worker agent |
| `ANTHROPIC_API_KEY` | - | Anthropic API key for Claude Code calls |
| `OPENAI_API_KEY` | - | OpenAI API key for Codex calls |
| `MIMO_API_KEY` | - | MiMo Platform key for OpenCode, MiMo Code, and optionally task planning via `UC_LLM_*` |
| `XIAOMI_API_KEY` | - | MiMo key for OMP's Xiaomi provider; OMP can also use `MIMO_API_KEY` |
| `DEEPSEEK_API_KEY` | - | DeepSeek key for the `deepseek-harness` agent and the `dsec` sandbox environment; also the OMP V4 Flash fallback |
| `DEEPSEEK_BASE_URL` | - | Optional DeepSeek endpoint override for proxy gateways (read by `dsh`) |
| `UC_CODEX_OPENROUTER` | `false` | Enable OpenRouter as the Codex CLI provider (requires `UC_CODING_AGENT=codex`) |
| `UC_OPENROUTER_MODEL` | `stealth/ox-alpha` | OpenRouter model slug used by the opt-in Codex provider |
| `UC_CODEX_WEB_SEARCH` | `disabled` | Codex native web-search mode; keep `disabled` for `stealth/ox-alpha`, which rejects that OpenAI-specific tool |
| `UC_OPENROUTER_REASONING_EFFORT` | `low` | Codex reasoning effort; `stealth/ox-alpha` requires reasoning to be enabled |
| `OPENROUTER_API_KEY` | - | OpenRouter API key used by the opt-in Codex provider |
| `MEMORY_LLM_API_KEY` | - | Hy-Memory cognitive-memory extraction LLM key (falls back to `OPENAI_API_KEY`) |
| `MEMORY_LLM_BASE_URL` | - | OpenAI-compatible LLM endpoint for Hy-Memory (DeepSeek recommended) |
| `MEMORY_LLM_MODEL` | - | LLM model slug for Hy-Memory fact/experience extraction |
| `MEMORY_EMBEDDER_API_KEY` | - | Hy-Memory embedder key (falls back to `OPENAI_API_KEY`) |
| `MEMORY_EMBEDDER_BASE_URL` | - | OpenAI-compatible embedder endpoint for Hy-Memory |
| `MEMORY_EMBEDDER_MODEL` | - | Embedder model slug for Hy-Memory |
| `MEMORY_EMBEDDING_DIMS` | - | Embedding dimension for Hy-Memory (match the embedder model) |
| `MEMORY_MODE` | `pro` | Hy-Memory mode: `lite` (raw embedding only) / `pro` (extraction + reconcile) / `ultra` (graph always on) |
| `MEMORY_DATA_DIR` | - | Hy-Memory local storage root; Compose mounts `/data/hy-memory` on a persistent volume |
| `MEMORY_ENABLE_GRAPH` | - | Optional relation graph in `pro` mode (`ultra` forces it on) |
| `MEMORY_LOG_LEVEL` | - | Hy-Memory SDK log level; the `--json` doctor path defaults it to `ERROR` to keep stdout pure |
| `UC_MEMORY_USER_ID` | `default` | Hy-Memory isolation coordinate (level 1) for the MCP tools |
| `UC_MEMORY_WORKSPACE` | - | Hy-Memory workspace coordinate (repository) for the MCP tools |
| `UC_MEMORY_BRANCH` | - | Hy-Memory branch coordinate for the MCP tools |
| `UC_SANDBOX_ENV_EXTRA` | - | Extra env vars passed to agent subprocesses, comma-separated (`*` suffix = prefix match). Agent subprocesses get a deny-by-default allowlist — only base system vars, `UC_*`, `MEMORY_*` (the hy-memory backend), proxy vars, and the per-agent credentials listed above are inherited from the host environment. Use this to widen the list; it is logged at worker startup. |

Docker Compose default credentials:

| Service | Host | Port | User | Password |
|---------|------|------|------|----------|
| PostgreSQL | localhost | 5432 | `ultimate_agents` | `ultimate_agents` |
| Qdrant REST | localhost | 6333 | - | - |
| Qdrant gRPC | localhost | 6334 | - | - |
| TiKV PD | localhost | 2379 | - | - |
| NATS | localhost | 4222 | - | - |
| NATS Monitor | localhost | 8222 | - | - |

## Development

### Running Tests

```bash
# Rust unit tests (no storage required)
cargo test --no-default-features

# Rust tests with indexing feature
cargo test --features indexing

# Rust tests with real storage (requires Docker Compose)
cargo test --features storage

# Python tests — the maturin build backend compiles the Rust extension
# as part of the install, so this one command is enough:
python -m pip install -e ".[test]"
pytest tests/python/ -v

# UC Orchestrator tests
cd packages/uc-orchestrator && npx tsc --noEmit
```

The editable install needs the Rust toolchain (`cargo`), `protobuf-compiler`
(`sudo apt-get install -y protobuf-compiler`) and `patchelf` (maturin bundles
libssl/libcrypto beside the extension). CI runs the no-install equivalent:
preinstall the runtime dependencies, build the extension into a venv, then
`PYTHONPATH=python pytest tests/python/ -v` — this is also how you run the
tests against a source tree without installing the project.

#### Integration tests (opt-in)

Tests marked `@pytest.mark.integration` skip unless `--integration` is
passed. They exercise real infrastructure; the same tests run for real in
CI's "Live NATS dispatch tests" step:

```bash
# 8 dispatch/dedup tests against a live JetStream broker
nats-server -js -sd /tmp/nats-js -p 4222 -m 8222 &
PYTHONPATH=python pytest tests/python/test_nats_live_dispatch.py \
    tests/python/test_nats_dedup_integration.py --integration

# PostgreSQL cold start + concurrent records (creates/drops a throwaway
# database; needs the project install, which brings psycopg[pool])
docker run -d --name uc-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
UC_RUNTIME_TEST_PG_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres \
    PYTHONPATH=python pytest tests/python/test_runtime_state.py --integration

# Full-stack terminal-outbox durability: Rust Gateway + NATS + PostgreSQL
UC_NATS_URL=nats://127.0.0.1:4222 \
UC_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/uc_gateway_test \
UC_TASK_BACKEND=postgres ./target/debug/uc-grpc-server &
UC_RUNTIME_TEST_NATS_URL=nats://127.0.0.1:4222 \
UC_RUNTIME_TEST_GATEWAY_DB=postgresql://postgres:postgres@127.0.0.1:5432/uc_gateway_test \
    PYTHONPATH=python pytest tests/python/test_inference_runtime_live.py --integration
```

Two tests in `test_runtime_state.py` are additionally gated on
`sys.platform == "win32"` — Windows file sharing-violation semantics do not
exist on Linux, so those only execute on Windows.

### Linting

```bash
# Rust
cargo clippy --workspace -- -D warnings
cargo fmt --all -- --check

# Python
ruff check python/ tests/ scripts/

# UC Orchestrator
cd packages/uc-orchestrator && npx tsc --noEmit
```

## License

MIT
