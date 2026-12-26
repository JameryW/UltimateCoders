# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Project Overview

**UltimateAgents** — 通用分布式 Agent 运行时，默认面向软件交付（Coding），同时支持 Personal、Research 与 Automation Agent。默认 Docker 应用由 Web Dashboard、Dashboard API、Rust Gateway、NATS 和 Python Worker 组成。OMP Extension 是可选的本机终端入口。系统共享分层 Memory，并集成多 Git 仓库的混合检索能力（Text + Semantic + AST）。

**产品入口与命名：** 公网预览 [agents.jameryw.dev](https://agents.jameryw.dev/)（旧 `uc.jameryw.dev` 以 308 重定向）。`/` 是默认中文、支持持久化 `中文 / EN` 切换的产品首页，含真实功能截图导览（Lightbox 键盘交互）、实时运行时卡片、执行闭环与工作流回放；`#/dashboard` 是 `UA` 品牌、适读性优化的运营 Dashboard（暗/亮主题、命令中心与 Realtime decision studio）；登录使用用户名+密码，默认用户名 `admin`，密码取 `DASHBOARD_PASSWORD`，否则回退 `UC_DASHBOARD_TOKEN`（仓库无硬编码密码）。品牌已统一为 UltimateAgents，Python 发行包/导入路径为 `ultimate-agents` / `ultimate_agents`；**但 protobuf 包名与 gRPC-Web/nginx 路径 `ultimate_coders`（及 `/ultimate_coders.`）有意保留以兼容已部署 Gateway，除非同步重建并滚动升级 Gateway，否则不要改线协议命名空间。**

## Architecture

- **Dashboard/Gateway** (独立部署):
  - **Web Dashboard** (React) + **Dashboard API** (FastAPI): 任务提交、监控和事件流
  - **Rust gRPC Server** (6 crates): uc-types, uc-engine, uc-grpc, uc-grpc-server, uc-media, uc-python
    - EngineService / TaskService / DashboardService / **WorkerService**
    - Realtime media gateway (`crates/uc-media`, feature `media`): Skydive-shaped full-duplex WebRTC audio/video + ordered JSON data channel, HTTP signaling `POST /realtime/sd` on `UC_MEDIA_ADDR` (default `:50052`). Decision agent `HttpDecisionAgent` calls the local `Valen-Team/Valen-CUA-Preview` service (`scripts/run-decision-service.ps1`, `UC_MEDIA_AGENT=decision`, default `http://127.0.0.1:8088/v1/decide`). See `crates/uc-media/README.md`.
    - Governance plane (PR01–PR06): CaseService / TriggerService / AttentionService / ProactiveService / ApprovalService
      + a NATS JSON bridge; docs in `docs/governance/`
    - WorkerRegistry — 能力感知调度（capabilities + load matching）
- **Distributed Worker** (独立部署, 可多实例扩缩容):
  - **Python Worker/Sandbox**: gRPC WorkerService 注册 + NATS subtask 执行
- **可选本机入口**: OMP Extension (TypeScript) 通过 `run-omp.sh` 启动，提供 `/uc` 命令和 LLM tools
- **桥接**: PyO3 FFI (本地) + gRPC-Web (Dashboard→Rust) + gRPC WorkerService (Worker→Gateway) + NATS (subtask dispatch)
- **存储**: TiKV (短期 Memory) + Qdrant (长期 Memory + 语义检索) + PostgreSQL (结构化元数据)
- **Agent modes**: `agent_kind` 是产品层任务意图（`coding` 默认、`personal`、`research`、`automation`），adapter 是底层执行器，两者独立。配置与扩展见 `python/ultimate_agents/agent/agent_kinds.py` 和 `docs/architecture/agent-modes.md`；非 Coding 任务可经 Dashboard REST / Orchestrator / NATS 提交，gRPC proto 暂未新增该字段。

## Repository Structure

```
ultimate-agents/
├── run-omp.sh               # Start optional native OMP extension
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
./run-omp.sh                 # Start optional native OMP extension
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
docker compose -f docker/docker-compose.yml --profile gateway up   # Start gateway (Rust gRPC server)
docker compose -f docker/docker-compose.yml --profile worker up --scale worker=3 worker  # Start 3 workers (SAME HOST only; configure external NATS/Gateway)
docker compose -f docker/docker-compose.yml -f docker/docker-compose.local.yml --profile app up  # Local checkout + all services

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
│  Dashboard/Gateway (独立部署)                      │
│                                                   │
│  Web Dashboard ──gRPC-Web──→ Rust gRPC Server    │
│  Dashboard API (FastAPI)       ├─ EngineService   │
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
4. **Merge arbitration** — the Orchestrator's `MergeArbiter` (Phase 2,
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

### Contract version lockstep (T1 #637)

Gateway and workers speak an execution contract identified by
`CONTRACT_VERSION` (`uc-types/src/envelope.rs` in Rust, `CONTRACT_VERSION`
in `python/ultimate_agents/nats_worker.py` — these two MUST be bumped
together). It is carried explicitly on `RegisterWorkerRequest` /
`WorkerHeartbeatRequest` and echoed on `uc.heartbeat`, and every
`uc.subtask.execute` dispatch carries an execution envelope
(`graph_id / node_id / attempt_id / idempotency_key / worker_epoch /
contract_version`).

**Upgrade order (cross-host deployments): upgrade and restart the GATEWAY
first, then the workers.** Enforcement:

- Non-empty version mismatch → registration and heartbeats are **refused**
  (`RegisterWorkerResponse.success=false` / `WorkerHeartbeatResponse.accepted=false`).
  A new worker pointed at an old gateway fails loudly at startup instead of
  half-working.
- Legacy workers (no version, e.g. not yet restarted after the gateway
  upgrade) are accepted for observability but are **never dispatched to**:
  `publish_ready_subtasks` keeps subtasks `Pending` and emits
  `tracing::warn` until a version-matched worker is online. Work queues
  visibly; it is never silently routed to a mismatched worker.
- Workers stay tolerant of envelope-less payloads during the window
  (T4 makes the worker side enforce the envelope).

## Key Types

- `EngineApi` trait (uc-types/src/engine.rs) — unified engine contract
- `EngineError` (uc-types/src/error.rs) — shared error types
- `ExecutionEnvelope` / `CONTRACT_VERSION` (uc-types/src/envelope.rs) — dispatch envelope + contract handshake
- `SearchQuery/SearchResult` (uc-types/src/search.rs) — hybrid search
- `MemoryKey/MemoryEntry` (uc-types/src/memory.rs) — layered memory
- `Task/Subtask/AgentEvent` (uc-types/src/agent.rs) — orchestration
- `WorkerRegistry/RegisteredWorker` (uc-grpc/src/worker_service.rs) — worker registration + capability discovery
- `MediaGateway` / `SessionCore` / `CommandAgent` / `HttpDecisionAgent` (uc-media) — Skydive-shaped full-duplex realtime sessions: `POST /realtime/sd`, Opus/H.264 tracks with STIME frame timing, ordered JSON data channel, frame-linked commands, safety gating, and asynchronous Valen-CUA-Preview decisions over `/v1/decide`
- `ValenDecisionEngine` / `build_decision` (python/ultimate_agents/realtime) — local Hugging Face Valen-CUA-Preview 4B decision service (4-bit NF4 on 8 GB GPUs, PyAV H.264 decoding, allowlisted click/label policy)

## Knowledge Layer (V2.0 evidence-first)

- `python/ultimate_agents/knowledge/` — `model.py` (Visibility / EvidenceKind / ClaimStatus /
  AttemptRef / KnowledgeScope / RevisionBinding), `rollout.py` (stages + budgets,
  `UC_KNOWLEDGE_STAGE` / `UC_RECOVERY_BUDGET_TOKENS` / `UC_KNOWLEDGE_RETRIEVAL_BUDGET_TOKENS`),
  `attempt_chain.py` (immutable attempt patch rounds),
  `evidence.py` (evidence / claim / validation ledger), `gate.py` (Epistemic Gate),
  `recovery.py` (bounded retry recovery view), `verdicts.py` (review/oracle/test verdict
  extraction), `claims.py` (failure/delivery claim producers + promotion callers),
  `integration.py` (merge/push receipts + repository promotion), `retrieval.py` (budgeted
  graph read face → `Tier.EVIDENCE` items), `signatures.py` (failure-signature normalization
  used by `repeated_failure_rate`), `metrics.py` (offline A-B harness:
  `python -m ultimate_agents.knowledge.metrics --state <url> [--signatures]`, where
  `--signatures` prints the normalized failure-signature histogram for calibration;
  procedure in `docs/architecture/knowledge-upgrade/runbook-ab-evaluation.md`), `dashboard.py` (bounded,
  log-safe overview: attempts/evidence/claims/pages counts plus gate allowed/denied and a
  denial-reason histogram; `python -m ultimate_agents.knowledge.dashboard --state <url>`,
  `GET /dashboard/api/knowledge` in `python/ultimate_agents/dashboard/app.py`, and the TaskDetail React panel
  `dashboard/src/components/panels/KnowledgeOverviewPanel.tsx` + `dashboard/src/lib/knowledge.ts`),
  plus P4 observations
  `survey.py` (AST survey), `deepen.py` (bounded read-only git deepening) and
  `pages.py` (versioned knowledge pages — a derived projection in the
  `knowledge_pages` namespace; the arbiter rebuilds the repository page after a
  canonical promotion (`integration._rebuild_pages`, T18), the dashboard read face
  counts them, and they never enter prompts or sync to Qdrant/TiKV (D7)).
- Authority is the existing PostgreSQL-backed `RuntimeState` (`UC_DATABASE_URL`, SQLite
  fallback) under namespaces `attempt_chain`, `knowledge_evidence`, `knowledge_claims`;
  no second database and no Rust Knowledge Authority service (see
  `docs/architecture/knowledge-upgrade/`).
- All behavior is off by default: `UC_KNOWLEDGE_STAGE` unset = `DISABLED`; stage `shadow`
  only captures evidence, stage `recovery` also injects prior-attempt evidence into retries,
  stage `graph` promotes accepted delivery claims to GRAPH and injects this task graph's
  already-promoted claims into the prompt (bounded read face), stage `canonical` lets the
  MergeArbiter promote merge/push receipts to REPOSITORY and rebuild the repository page.
  The planner-side view budget is the Rust-side `UC_PLANNER_VIEW_BUDGET_BYTES`
  (`crates/uc-types/src/envelope.rs`, default 8192, clamp 512–8192).
- Worker hook points: `_record_attempt_round` / `_record_attempt_evidence` (after the sandbox
  result), `_record_delivery_evidence` / `_record_delivery_claim` (after workspace release),
  `_recovery_context_block` (attempt > 0), `_knowledge_context_items` (stage ≥ `graph`,
  before `subtask_started`); orchestrator hook: `MergeArbiter._record_integration`
  after the base-branch push. Every captured record stays attempt-scoped until the gate
  promotes it; promotion denials never mutate the claim.

## Opt-in execution wirings

Forty-one upgrades from the architecture ledger (periods 1–23) now have live callers, all behind
env flags that default to false. Run `python -m ultimate_agents.agent.wiring_status` (add
`--json` for machines) to print each wiring's ledger item, surface, flags and state: `on`,
`blocked` (flag set but a prerequisite such as `UC_PROBE_RECOVERY` is not, so nothing runs) or
`off`. The registry lives in `python/ultimate_agents/agent/wiring_status.py`, and its test
checks every row against the source tree, so a rename cannot leave a stale entry. The dashboard
serves the same evaluated rows at /dashboard/api/wiring (subject to the dashboard token) and renders
them in the TaskDetail execution-wirings panel. Pass --coverage to list architecture-map rows
still marked `module only` (the open wiring debt), --partials to list rows whose map state
is `wired (partial)`, and --triage to see every triaged row's
decision - open, superseded, archived or library-only (the table lives in
`python/ultimate_agents/agent/wiring_triage.py`). Per-item
design notes are under `docs/architecture/` in the `v<N>-upgrade` map for the ledger period that
introduced the mechanism.

## Agent Skills

### Issue tracker

GitHub Issues are preferred, with a local Markdown fallback when `gh` is unavailable or unauthenticated. See `docs/agents/issue-tracker.md`.

### Triage labels

Use the canonical state and category mapping in `docs/agents/triage-labels.md`.

### Domain docs

This is a single-context repository. See `docs/agents/domain.md` for the glossary and ADR reading rules.

## Codex Issue Workflow

For a new product capability, a multi-ticket initiative, or a named tracker ticket, load `$ultimateagents-issue-flow`. It owns the Matt-skills-to-Trellis handoff, tracker fallback, isolated-task rule, and quality gates. See `docs/workflows/codex-issue-flow.md` for the human quick start.

## Repository

- **Remote:** https://github.com/JameryW/UltimateAgents
- **Default branch:** main
