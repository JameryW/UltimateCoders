# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**UltimateAgents** — 通用分布式 Agent 运行时，分为 **Orchestrator/Gateway** 和 **Distributed Worker** 两个独立部署单元。默认工作负载是软件交付，同时通过 `agent_kind` 支持 Personal、Research 与 Automation Agent。Gateway 以 OMP Extension + Rust gRPC Server 为核心，Worker 以 Python 为执行引擎，通过 NATS 消息 + gRPC WorkerService 通信，共享分层 Memory，并集成多 Git 仓库的混合检索能力（Text + Semantic + AST）。

**产品入口与命名：** 公网预览 [agents.jameryw.dev](https://agents.jameryw.dev/)（旧 `uc.jameryw.dev` 以 308 重定向）。`/` 是默认中文、支持持久化 `中文 / EN` 切换的产品首页，含真实功能截图导览（Lightbox 键盘交互）、实时运行时卡片、执行闭环与工作流回放；`#/dashboard` 是 `UA` 品牌、适读性优化的运营 Dashboard（暗/亮主题、命令中心与 Realtime decision studio）；登录使用用户名+密码，默认用户名 `admin`，密码取 `DASHBOARD_PASSWORD`，否则回退 `UC_DASHBOARD_TOKEN`（仓库无硬编码密码）。品牌已统一为 UltimateAgents，Python 发行包/导入路径为 `ultimate-agents` / `ultimate_agents`；**但 protobuf 包名与 gRPC-Web/nginx 路径 `ultimate_coders`（及 `/ultimate_coders.`）有意保留以兼容已部署 Gateway，除非同步重建并滚动升级 Gateway，否则不要改线协议命名空间。**

## Architecture

- **Orchestrator/Gateway** (独立部署):
  - **OMP Extension** (TypeScript): UC Orchestrator — 任务编排 + UI 组件 + LLM tools + Coding Agent
  - **Rust gRPC Server** (6 crates): uc-types, uc-engine, uc-grpc, uc-grpc-server, uc-media, uc-python
    - EngineService / TaskService / DashboardService / **WorkerService**
    - Realtime media gateway (`crates/uc-media`, feature `media`): Skydive-shaped full-duplex WebRTC audio/video + ordered JSON data channel, HTTP signaling `POST /realtime/sd` on `UC_MEDIA_ADDR` (default `:50052`). Decision agent `HttpDecisionAgent` calls the local `Valen-Team/Valen-CUA-Preview` service (`scripts/run-decision-service.ps1`, `UC_MEDIA_AGENT=decision`, default `http://127.0.0.1:8088/v1/decide`). See `crates/uc-media/README.md`.
    - Governance plane (PR01–PR06): CaseService / TriggerService / AttentionService / ProactiveService / ApprovalService
      + a NATS JSON bridge; docs in `docs/governance/`
    - WorkerRegistry — 能力感知调度（capabilities + load matching）
- **Distributed Worker** (独立部署, 可多实例扩缩容):
  - **Python Worker/Sandbox**: gRPC WorkerService 注册 + NATS subtask 执行
- **桥接**: PyO3 FFI (本地) + gRPC-Web (OMP→Rust) + gRPC WorkerService (Worker→Gateway) + NATS (subtask dispatch)
- **存储**: TiKV (短期 Memory) + Qdrant (长期 Memory + 语义检索) + PostgreSQL (结构化元数据)
- **Agent modes**: 产品层 `agent_kind`（`coding` 默认、`personal`、`research`、`automation`）与底层 adapter 分离；Profile 目录在 `python/ultimate_agents/agent/agent_kinds.py`，契约见 `docs/architecture/agent-modes.md`。

## Repository Structure

```
ultimate-agents/
├── run-omp.sh               # Start OMP with UC extension (primary entry point)
├── run-gateway.sh           # Manage standalone containerized gateway
├── run-cluster.sh           # Start local distributed cluster (NATS + workers)
├── Cargo.toml               # Rust workspace root
├── pyproject.toml            # Maturin build config
├── crates/                   # Rust core engine (Gateway)
│   ├── uc-types/             #   Shared types + EngineApi trait
│   ├── uc-engine/            #   LocalEngine + sandbox + scheduler
│   ├── uc-grpc/              #   gRPC server/client + proto + broadcast + WorkerRegistry
│   ├── uc-grpc-server/       #   Standalone gRPC server binary
│   ├── uc-media/             #   Realtime WebRTC audio/video/data media gateway
│   └── uc-python/            #   PyO3 Python binding
├── packages/
│   └── uc-orchestrator/     # OMP extension (TypeScript)
│       └── src/
│           ├── extension.ts  #   Commands, shortcuts, renderers
│           ├── orchestrator/ #   Core logic + events + bridges
│           ├── ui/           #   pi-tui components
│           └── agents/       #   LLM role prompts
├── python/ultimate_agents/  # Python layer (Worker)
│   ├── agent/               #   Worker, Sandbox, Scheduler
│   ├── dashboard/           #   FastAPI metrics + SSE
│   ├── search/              #   SearchQuery builder
│   └── memory/              #   Memory read/write
├── dashboard/               # Vite + React web dashboard
├── docker/                  # Dockerfiles + compose + configs
│   ├── docker-compose.yml   #   gateway + worker separated services
│   ├── Dockerfile           #   Python worker image
│   └── Dockerfile.grpc      #   Rust gateway image
├── tests/python/            # Python tests
└── vendor/oh-my-pi/         # OMP upstream (submodule)
```

## Build & Run

```bash
cargo check                  # Check all crates
cargo test -p uc-engine      # Run engine tests (no features)
maturin develop              # Build Rust extension + install
cargo run -p uc-grpc-server  # Start gRPC gateway server
./run-omp.sh                 # Start OMP with UC extension (primary)
./run-omp.sh --server        # Also start gRPC server in background
./run-omp.sh --build         # Ensure Python package is built first
./run-omp.sh --standalone    # Standalone: gateway in a container (in-memory/external storage)
./run-omp.sh --standalone --docker  # Standalone gateway + local storage containers

# Standalone gateway container manager (storage external or in-memory fallback)
./run-gateway.sh up          # Gateway container only (no storage containers)
./run-gateway.sh up --docker # Gateway + local storage (TiKV/Qdrant/PG/NATS)
./run-gateway.sh down [--docker]  # Stop (add --docker to also stop storage)
./run-gateway.sh status|logs

# Distributed cluster (local)
./run-cluster.sh                          # NATS + gRPC + N workers + OMP
./run-cluster.sh --standalone --workers 2 # Container gateway + storage + host workers

# Distributed deployment (Docker, raw compose)
docker compose --profile gateway up   # Start gateway (Rust gRPC server)
docker compose --profile worker up --scale worker=3  # Start 3 workers (SAME HOST only)
docker compose --profile app up       # Start all services (gateway + orchestrator + workers)

# Gateway-only standalone (storage external, no TiKV/Qdrant/PG/NATS started)
# Inject external storage addresses via env/.env; empty = in-memory fallback
docker compose -f docker/docker-compose.gateway.yml up   # or: ./run-gateway.sh up
```

### Cross-platform (Mac / Linux / Windows)

The docker setup runs on all three. Scripts are bash — Windows users run
them inside **WSL2** (with Docker Desktop's WSL integration); `lsof` is
available there.

- **Workspace mount** — the gateway indexes host repos via
  `uc.repos.yaml` `scan_dirs`. The host path is machine-specific, so it
  is NOT hardcoded in `docker-compose.yml`. Copy
  `docker/docker-compose.override.example.yml` →
  `docker/docker-compose.override.yml` (git-ignored) and set
  `UC_WORKSPACE_HOST` in `docker/.env` to your path (same path in/out of
  the container, so `scan_dirs` need no remapping):
  - Mac: `/Users/<you>/aiworks`
  - Linux / WSL2: `/home/<you>/aiworks` (WSL2 uses the Linux path, not `C:\`)
  - To run WITHOUT local indexing: delete the override file (or never
    create it) and leave `UC_WORKSPACE_HOST` unset. With the override
    present, `UC_WORKSPACE_HOST` is required (`:?` errors loudly on empty)
    — an empty value does NOT silently skip the mount.
- **docker.sock** — `/var/run/docker.sock` works on Mac, Linux, and
  Windows Docker Desktop (auto-mapped to the named pipe). ScaleWorkers
  is cross-platform as-is.

### Distributed (cross-host) scaling

By default `docker compose --scale worker=N` scales workers on the
**same host** only — the gateway shells out to the local docker daemon.
Set **`UC_SCALE_HOSTS`** on the gateway to fan the ScaleWorkers "scale"
action out over multiple hosts:

```
UC_SCALE_HOSTS="local,ssh://user@host-b,ssh://user@host-c"
```

Comma/semicolon-separated docker connection specs; `local` = the daemon
the gateway itself reaches (no override). Each non-local spec is passed
as `DOCKER_HOST` for that invocation (`ssh://user@host` needs no
pre-registered docker context). The target count is split evenly across
hosts (first hosts take the remainder) and each host runs its own
compose command; one unreachable host does not block the others, and
failures are reported per host in the response. Set
**`UC_SCALE_DRY_RUN=true`** to validate the plan first: the scale action
then reports the per-host shares it *would* apply (`DRY-RUN: … local=2,
ssh://…=3 …`) without invoking docker on any host — including skipping
the compose-file pre-check — so a typo'd host list is caught before real
side effects.

Remote workers additionally need (their own compose/env):
- a gateway address reachable from their host (`UC_GATEWAY_ADDR`),
- code sync via an external git remote (`UC_REPO_URL`, see below).

The distributed worker + external-git design is already cross-host-safe
at the data level: each host runs its own compose and clones from the same
external git remote, and git merge-time arbitration reconciles concurrent
edits.

## Deployment Architecture

```
┌─────────────────────────────────────────────────┐
│  Orchestrator/Gateway (独立部署)                   │
│                                                   │
│  OMP Extension ──gRPC-Web──→ Rust gRPC Server    │
│  (TypeScript)                  ├─ EngineService   │
│                                ├─ TaskService     │
│                                ├─ DashboardService│
│                                └─ WorkerService   │
│                                      │            │
│                                  WorkerRegistry   │
└──────────────────────────┬──────────┬─────────────┘
                           │          │
                    gRPC   │          │ NATS
                  (register)│         │ (dispatch)
                           │          │
┌──────────────────────────┴──────────┴─────────────┐
│  Distributed Workers (独立部署, 可多实例)             │
│                                                     │
│  Python Worker                                      │
│  ├─ gRPC: RegisterWorker + Heartbeat + Deregister   │
│  └─ NATS: subscribe uc.subtask.execute              │
└─────────────────────────────────────────────────────┘
```

## Distributed Worker + External Git Deployment

Workers run containerized and sync code from an **external git remote**
(GitHub/GitLab), which is the unified source of truth across hosts.
Push and merge arbitration are **opt-in** (off by default unless
`UC_REPO_URL` is set — without it the legacy local-only workspace mode
is used).

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `UC_REPO_URL` | _(empty)_ | External git remote URL. Empty = local-only workspace (legacy). |
| `UC_REPO_BASE_BRANCH` | `main` | Base branch workers branch off and the arbiter merges into. |
| `UC_GIT_TOKEN` | _(empty)_ | PAT injected via `GIT_ASKPASS` (never on the URL / in args). |
| `UC_GIT_FETCH_ON_ACQUIRE` | `true` | `git fetch` before each worktree acquire. |
| `UC_GIT_PUSH_ON_RELEASE` | `false` | Push the `uc/subtask/<id>` branch back to the remote on release. |
| `UC_GIT_MERGE_ARBITRATE` | _(env)_ | When set, the Orchestrator's `MergeArbiter` merges completed subtask branches into `origin/main` and pushes `main`. |

### Flow

1. **Clone** — on first start, each worker clones `UC_REPO_URL` into a
   persistent volume (`worker_workspace:/workspace`); subsequent starts
   reuse the clone.
2. **Worktree isolation** — each subtask acquires a git worktree branched
   off `origin/<base_branch>`, so concurrent subtasks never collide.
3. **Push** — on release, the worker (when `UC_GIT_PUSH_ON_RELEASE=true`)
   pushes its branch `uc/subtask/<id>` to the remote. Workers **never**
   touch `main`.
4. **Merge arbitration** — the Orchestrator's `MergeArbiter` (opt-in,
   when `UC_GIT_MERGE_ARBITRATE` is set) fetches each `uc/subtask/<id>`
   branch, merges it into `origin/main` (escalating to the in-memory
   `ConflictResolver` on git conflict), and pushes `main`. The arbiter is
   the **only** writer of `main`.

### Conflict model

- `DistributedConflictDetector` is an **advisory** in-process scheduling
  hint (it is NOT a distributed lock — it never touches the network for
  locking). It reduces the probability of same-process file overlap.
- The **authoritative** cross-worker conflict point is git merge-time
  (`MergeArbiter`). Two workers on different hosts editing the same file
  are reconciled when their subtask branches merge into `main`.

## Key Types

- `EngineApi` trait (uc-types/src/engine.rs) — unified engine contract
- `EngineError` (uc-types/src/error.rs) — shared error types
- `SearchQuery/SearchResult` (uc-types/src/search.rs) — hybrid search
- `MemoryKey/MemoryEntry` (uc-types/src/memory.rs) — layered memory
- `Task/Subtask/AgentEvent` (uc-types/src/agent.rs) — orchestration
- `WorkerRegistry/RegisteredWorker` (uc-grpc/src/worker_service.rs) — worker registration + capability discovery
- `MediaGateway` / `SessionCore` / `CommandAgent` / `HttpDecisionAgent` (uc-media) — Skydive-shaped full-duplex realtime sessions: `POST /realtime/sd`, Opus/H.264 tracks with STIME frame timing, ordered JSON data channel, frame-linked commands, safety gating, and asynchronous Valen-CUA-Preview decisions over `/v1/decide`
- `ValenDecisionEngine` / `build_decision` (python/ultimate_agents/realtime) — local Hugging Face Valen-CUA-Preview 4B decision service (4-bit NF4 on 8 GB GPUs, PyAV H.264 decoding, allowlisted click/label policy)

## Repository

- **Remote:** https://github.com/JameryW/UltimateAgents
- **Default branch:** main
