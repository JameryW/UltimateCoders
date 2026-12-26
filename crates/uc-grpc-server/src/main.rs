//! UltimateAgents gRPC Server
//!
//! Standalone binary that starts a tonic gRPC server with LocalEngine.
//! Serves EngineService, TaskService, and the standard gRPC Health service.
//!
//! When NATS is available (via `UC_NATS_URL` env var), TaskService will
//! publish task submissions to NATS for the Python Orchestrator to process.
//! When NATS is unavailable, falls back to local task decomposition.
//!
//! Task persistence can be configured via `UC_TASK_BACKEND`:
//! - `memory` (default): in-memory HashMap, no persistence across restarts
//! - `postgres`: PostgreSQL-backed, requires `UC_DATABASE_URL`
//!
//! Event persistence can be configured via `UC_EVENT_BACKEND`:
//! - `memory` (default): in-memory, events lost on restart
//! - `nats`: NATS JetStream (durable), requires `UC_NATS_URL`
//!
//! Schedule persistence can be configured via `UC_SCHEDULE_BACKEND`:
//! - `memory` (default): in-memory, jobs lost on restart
//! - `postgres`: jobs survive restarts (`SchedulerService::start()` recovers
//!   them), requires `UC_DATABASE_URL`; migrations run idempotently on boot
//!
//! tonic-web is enabled for gRPC-Web browser support (unary + server-streaming).
//! CORS is configured to allow dashboard origins.

mod governance_boot;
#[cfg(feature = "media")]
mod media_boot;
mod window_watcher;

use std::net::SocketAddr;
use std::sync::Arc;
use uc_engine::repos_config::{build_index_requests, load_repos_config};
// `PostgresScheduleStore` is only referenced by the storage-feature
// connection helper, so gate the import to avoid an unused-import warning
// in non-storage builds.
#[cfg(feature = "storage")]
use uc_engine::scheduler::PostgresScheduleStore;
use uc_engine::scheduler::{config::SchedulerFileConfig, ScheduleStore};
use uc_engine::{EngineConfig, LocalEngine};
use uc_grpc::server::{health_reporter, GrpcServer};
use uc_grpc::AuthInterceptor;
use uc_types::EngineApi;

use tokio::net::TcpListener;
use tokio_stream::wrappers::TcpListenerStream;
use tonic::transport::Server;
use tonic_web::GrpcWebLayer;
use tower_http::cors::{AllowOrigin, Any, CorsLayer};
use tracing_subscriber::EnvFilter;

async fn bind_gateway_listener(addr: SocketAddr) -> Result<TcpListener, std::io::Error> {
    TcpListener::bind(addr).await
}

/// Outcome of a durable-backend decision (see the `resolve_*_choice`
/// helpers). Kept separate from the async connection steps so every
/// env-gating matrix is unit-testable without touching the process
/// environment or the network.
#[derive(Debug, PartialEq, Eq)]
enum BackendChoice {
    /// Build the durable backend at this URL.
    Durable(String),
    /// Fall back to the in-memory implementation. `warn` is true when the
    /// user explicitly opted into durability and silently loses it.
    Memory { reason: String, warn: bool },
}

/// Shared decision logging: explicit-opt-in degradation warns, plain
/// defaults stay informational.
fn log_backend_decision(reason: &str, warn: bool) {
    if warn {
        tracing::warn!("{reason}");
    } else {
        tracing::info!("{reason}");
    }
}

// ── Event store (`UC_EVENT_BACKEND`) ─────────────────────────────

/// Decide the event store from env values WITHOUT touching the process
/// environment or NATS. `messaging_feature` mirrors
/// `cfg!(feature = "messaging")`.
///
/// Semantics (mirrors `resolve_schedule_store_choice`):
/// - `nats` + `UC_NATS_URL` + messaging feature → [`BackendChoice::Durable`]
/// - `nats` with missing/empty URL or without the messaging feature →
///   in-memory with a warning
/// - anything else → in-memory, informational
fn resolve_event_store_choice(
    backend: Option<&str>,
    nats_url: Option<&str>,
    messaging_feature: bool,
) -> BackendChoice {
    match (backend, nats_url, messaging_feature) {
        (Some("nats"), Some(url), true) if !url.is_empty() => {
            BackendChoice::Durable(url.to_string())
        }
        (Some("nats"), _, true) => BackendChoice::Memory {
            reason: "UC_EVENT_BACKEND=nats but UC_NATS_URL not set, \
                     falling back to in-memory event store"
                .to_string(),
            warn: true,
        },
        (Some("nats"), _, false) => BackendChoice::Memory {
            reason: "UC_EVENT_BACKEND=nats but messaging feature not enabled, \
                     using in-memory event store"
                .to_string(),
            warn: true,
        },
        _ => BackendChoice::Memory {
            reason: "EventStore using in-memory (events lost on restart)".to_string(),
            warn: false,
        },
    }
}

/// Connect to NATS JetStream and wrap the event store. Any failure degrades
/// to the in-memory store rather than aborting startup.
#[cfg(feature = "messaging")]
async fn connect_nats_event_store(url: &str) -> Arc<dyn uc_engine::EventStore> {
    match uc_engine::NatsEventStore::new(url).await {
        Ok(store) => {
            tracing::info!("EventStore using NATS JetStream (durable)");
            Arc::new(store)
        }
        Err(e) => {
            tracing::warn!("NATS event store failed: {}, using in-memory", e);
            Arc::new(uc_engine::InMemoryEventStore::new())
        }
    }
}

/// Non-messaging stub: the resolver never yields `Nats` without the
/// messaging feature, so this is defensive only.
#[cfg(not(feature = "messaging"))]
async fn connect_nats_event_store(_url: &str) -> Arc<dyn uc_engine::EventStore> {
    Arc::new(uc_engine::InMemoryEventStore::new())
}

// ── Task backend (`UC_TASK_BACKEND`) ─────────────────────────────

/// Decide the task backend from env values WITHOUT touching the process
/// environment or PostgreSQL. `storage_feature` mirrors
/// `cfg!(feature = "storage")`.
fn resolve_task_backend_choice(
    backend: Option<&str>,
    db_url: Option<&str>,
    storage_feature: bool,
) -> BackendChoice {
    match (backend, db_url, storage_feature) {
        (Some("postgres"), Some(url), true) if !url.is_empty() => {
            BackendChoice::Durable(url.to_string())
        }
        (Some("postgres"), _, true) => BackendChoice::Memory {
            reason: "UC_TASK_BACKEND=postgres but UC_DATABASE_URL not set, \
                     falling back to in-memory task backend"
                .to_string(),
            warn: true,
        },
        (Some("postgres"), _, false) => BackendChoice::Memory {
            reason: "UC_TASK_BACKEND=postgres but storage feature not enabled, \
                     using in-memory"
                .to_string(),
            warn: true,
        },
        _ => BackendChoice::Memory {
            reason: "TaskStore using in-memory backend".to_string(),
            warn: false,
        },
    }
}

/// Connect to PostgreSQL and wrap the task backend. Mirrors
/// `connect_postgres_schedule_store`. Any failure degrades to the in-memory
/// backend rather than aborting startup.
#[cfg(feature = "storage")]
async fn connect_postgres_task_backend(url: &str) -> Arc<dyn uc_engine::TaskStoreBackend> {
    match uc_engine::PostgresTaskBackend::new(url).await {
        Ok(backend) => {
            tracing::info!("TaskStore using PostgreSQL backend");
            Arc::new(backend)
        }
        Err(e) => {
            tracing::warn!("PostgreSQL task backend failed: {}, using in-memory", e);
            Arc::new(uc_engine::InMemoryTaskBackend::new())
        }
    }
}

/// Non-storage stub: the resolver never yields `Postgres` without the
/// storage feature, so this is defensive only.
#[cfg(not(feature = "storage"))]
async fn connect_postgres_task_backend(_url: &str) -> Arc<dyn uc_engine::TaskStoreBackend> {
    Arc::new(uc_engine::InMemoryTaskBackend::new())
}

/// Create a TaskStoreBackend and EventStore based on environment configuration.
///
/// # Task backend (`UC_TASK_BACKEND`)
/// - `postgres` + `UC_DATABASE_URL`: PostgreSQL persistence
/// - Default: in-memory (no persistence across restarts)
///
/// # Event store (`UC_EVENT_BACKEND`)
/// - `nats` + `UC_NATS_URL`: NATS JetStream (durable, survives restart)
/// - Default: in-memory (events lost on restart)
///
/// The event store is constructed first (it may be shared across task
/// backend variants) and then threaded into the selected task backend.
async fn create_task_backend() -> (
    Arc<dyn uc_engine::TaskStoreBackend>,
    Arc<dyn uc_engine::EventStore>,
) {
    let event_store: Arc<dyn uc_engine::EventStore> = match resolve_event_store_choice(
        std::env::var("UC_EVENT_BACKEND").as_deref().ok(),
        std::env::var("UC_NATS_URL").as_deref().ok(),
        cfg!(feature = "messaging"),
    ) {
        BackendChoice::Durable(url) => connect_nats_event_store(&url).await,
        BackendChoice::Memory { reason, warn } => {
            log_backend_decision(&reason, warn);
            Arc::new(uc_engine::InMemoryEventStore::new())
        }
    };

    let task_backend: Arc<dyn uc_engine::TaskStoreBackend> = match resolve_task_backend_choice(
        std::env::var("UC_TASK_BACKEND").as_deref().ok(),
        std::env::var("UC_DATABASE_URL").as_deref().ok(),
        cfg!(feature = "storage"),
    ) {
        BackendChoice::Durable(url) => connect_postgres_task_backend(&url).await,
        BackendChoice::Memory { reason, warn } => {
            log_backend_decision(&reason, warn);
            Arc::new(uc_engine::InMemoryTaskBackend::new())
        }
    };

    (task_backend, event_store)
}

/// Decide the schedule store from env values WITHOUT touching the process
/// environment or the database. `storage_feature` mirrors
/// `cfg!(feature = "storage")` (passed in by the caller so every branch is
/// reachable from tests regardless of the compiled feature set).
///
/// Semantics (mirrors `UC_TASK_BACKEND` / `UC_EVENT_BACKEND`):
/// - `postgres` + `UC_DATABASE_URL` + storage feature → durable PG store
/// - `postgres` with missing/empty URL or without the storage feature →
///   in-memory with a warning (explicit opt-in degraded)
/// - anything else (unset / `memory` / unknown) → in-memory, informational
fn resolve_schedule_store_choice(
    backend: Option<&str>,
    db_url: Option<&str>,
    storage_feature: bool,
) -> BackendChoice {
    match (backend, db_url, storage_feature) {
        (Some("postgres"), Some(url), true) if !url.is_empty() => {
            BackendChoice::Durable(url.to_string())
        }
        (Some("postgres"), _, true) => BackendChoice::Memory {
            reason: "UC_SCHEDULE_BACKEND=postgres but UC_DATABASE_URL not set".to_string(),
            warn: true,
        },
        (Some("postgres"), _, false) => BackendChoice::Memory {
            reason: "UC_SCHEDULE_BACKEND=postgres but storage feature not enabled".to_string(),
            warn: true,
        },
        _ => BackendChoice::Memory {
            reason: "SchedulerService using in-memory store (jobs lost on restart)".to_string(),
            warn: false,
        },
    }
}

/// Connect to PostgreSQL and wrap the store. Split from the decision above
/// so `create_schedule_store` reads declaratively. `PostgresScheduleStore::
/// connect` builds a dedicated pool + runs idempotent migrations
/// (`scheduled_tasks` + `execution_history`). Mirrors
/// `PostgresTaskBackend::new`. Any failure degrades to `None` (in-memory)
/// rather than aborting startup.
#[cfg(feature = "storage")]
async fn connect_postgres_schedule_store(url: &str) -> Option<Arc<dyn ScheduleStore>> {
    match PostgresScheduleStore::connect(url).await {
        Ok(store) => {
            tracing::info!("SchedulerService using PostgreSQL schedule store (durable)");
            Some(Arc::new(store) as Arc<dyn ScheduleStore>)
        }
        Err(e) => {
            tracing::warn!(
                "PostgreSQL schedule store unavailable: {}, using in-memory",
                e
            );
            None
        }
    }
}

/// Non-storage stub: the resolver never yields `Postgres` without the
/// storage feature, so this is defensive only.
#[cfg(not(feature = "storage"))]
async fn connect_postgres_schedule_store(_url: &str) -> Option<Arc<dyn ScheduleStore>> {
    None
}

/// Create a scheduler `ScheduleStore` based on environment configuration.
///
/// # Schedule backend (`UC_SCHEDULE_BACKEND`)
/// - `postgres` + `UC_DATABASE_URL`: PostgreSQL persistence (survives restart;
///   jobs recovered by `SchedulerService::start()` on boot)
/// - Default / unset: in-memory (no persistence — jobs lost on restart)
///
/// Returns `None` for the in-memory case (the engine constructs an
/// in-memory store itself when no store is injected). Mirrors the
/// `UC_TASK_BACKEND` / `UC_EVENT_BACKEND` activation pattern. On connection
/// failure or missing `UC_DATABASE_URL`, falls back to `None` with a warning
/// rather than aborting startup.
async fn create_schedule_store() -> Option<Arc<dyn ScheduleStore>> {
    let choice = resolve_schedule_store_choice(
        std::env::var("UC_SCHEDULE_BACKEND").as_deref().ok(),
        std::env::var("UC_DATABASE_URL").as_deref().ok(),
        cfg!(feature = "storage"),
    );
    match choice {
        BackendChoice::Durable(url) => connect_postgres_schedule_store(&url).await,
        BackendChoice::Memory { reason, warn } => {
            log_backend_decision(&reason, warn);
            None
        }
    }
}

// ── Graph row tables (T2: `UC_DATABASE_URL` / `UC_GRAPH_SHADOW` / `UC_GRAPH_IMPORT_DIR`) ──

/// Graph shadow mode activates on the exact value `"on"` — anything else
/// (unset, empty, `0`, `false`, garbage) stays off. Off is the default and
/// the only behavior-safe setting; this is a decision function so the matrix
/// is unit-tested without touching the process environment.
fn resolve_graph_shadow_choice(shadow: Option<&str>) -> bool {
    matches!(shadow, Some("on"))
}

/// Construct the graph store on the task backend's database
/// (`UC_DATABASE_URL` — same source; the `UC_PG_URL` split lives in
/// metadata and is being unified under P1, not here). `connect` runs the
/// graph migrations under the #631 advisory lock; then:
///
/// - Source A: backfill from the PG `tasks` table — idempotent
///   (`ON CONFLICT DO NOTHING`), re-runs are no-ops.
/// - Source B (only when `UC_GRAPH_IMPORT_DIR` is explicitly set): one-time
///   import of `.uc/tasks/*.json` for graphs that are NOT already in PG.
///   Files are never written back — the direction is strictly files→graph.
///
/// Any failure degrades to `None` with a warning; startup never aborts.
#[cfg(feature = "storage")]
async fn setup_graph_store() -> Option<Arc<uc_engine::GraphStore>> {
    let url = match std::env::var("UC_DATABASE_URL") {
        Ok(u) if !u.is_empty() => u,
        _ => {
            tracing::info!("UC_DATABASE_URL not set — graph row tables skipped");
            return None;
        }
    };
    let store = match uc_engine::GraphStore::connect(&url).await {
        Ok(s) => Arc::new(s),
        Err(e) => {
            tracing::warn!("Graph store unavailable: {} — graph row tables skipped", e);
            return None;
        }
    };

    match store.backfill_from_tasks_table().await {
        Ok(stats) => tracing::info!(
            graphs = stats.graphs,
            nodes = stats.nodes,
            attempts = stats.attempts,
            completions = stats.completions,
            skipped_existing = stats.skipped_existing,
            "Graph backfill (source A: tasks table) complete"
        ),
        Err(e) => tracing::warn!("Graph backfill (source A) failed: {}", e),
    }

    if let Ok(dir) = std::env::var("UC_GRAPH_IMPORT_DIR") {
        if !dir.is_empty() {
            match store.import_tasks_dir(std::path::Path::new(&dir)).await {
                Ok(stats) => tracing::info!(
                    graphs = stats.graphs,
                    nodes = stats.nodes,
                    skipped_existing = stats.skipped_existing,
                    path = %dir,
                    "Graph import (source B: .uc dir) complete"
                ),
                Err(e) => tracing::warn!("Graph import (source B) failed: {}", e),
            }
        }
    }

    Some(store)
}

/// Load `uc.repos.yaml` and index all configured workspace repos into the engine.
///
/// Resolution order: `UC_REPOS_CONFIG` env, then `./uc.repos.yaml`, then
/// `./uc.repos.yml`, then skip (no error). Indexes explicit `repos` entries
/// (local_path only) and `scan_dirs` auto-discoveries, all tagged with the
/// config's `workspace_id`. Per-repo failures log a warning but do not abort
/// startup (tolerant, mirrors Python worker behavior).
async fn index_workspace_repos(engine: &LocalEngine) {
    let cfg = match load_repos_config(None) {
        Some(c) => c,
        None => {
            tracing::info!("No uc.repos.yaml found; skipping workspace repo indexing");
            return;
        }
    };
    let workspace_id = cfg.workspace_id.clone();
    let requests = build_index_requests(&cfg);
    if requests.is_empty() {
        tracing::info!(
            workspace_id = %workspace_id,
            "uc.repos.yaml loaded but no indexable repos (all remote-only or empty)"
        );
        return;
    }
    let total = requests.len();
    tracing::info!(
        workspace_id = %workspace_id,
        total = total,
        "Indexing workspace repos from uc.repos.yaml"
    );
    let mut ok = 0usize;
    for req in requests {
        let repo_id = req.repo.repo_id.clone();
        match engine.index_repo(req).await {
            Ok(resp) => {
                ok += 1;
                tracing::info!(
                    repo_id = %repo_id,
                    files = resp.files_indexed,
                    "Indexed workspace repo"
                );
            }
            Err(e) => {
                tracing::warn!(repo_id = %repo_id, error = %e, "Failed to index workspace repo");
            }
        }
    }
    tracing::info!(
        workspace_id = %workspace_id,
        indexed = ok,
        total = total,
        "Workspace repo indexing complete"
    );
}

/// Provision the `UC_SUBTASKS` JetStream stream (T5 #641 / D4 #633 Q1).
///
/// Stream creation moved to the gateway provisioning side: workers fail
/// fast on their durable consumer instead of creating the stream themselves
/// (and silently falling back to a core-NATS at-most-once path). Idempotent
/// get-or-create — an existing stream is left untouched, apart from the
/// per-worker subject check below. A failure does not abort startup, but it
/// is logged as an error: the dispatch plane will report
/// `TransportUnavailable` and the executor selector will hold
/// `requires_worker` nodes in READY until the stream exists.
#[cfg(feature = "messaging")]
async fn ensure_subtasks_stream(client: &async_nats::Client) {
    use async_nats::jetstream::stream::{Config, RetentionPolicy};
    let js = async_nats::jetstream::new(client.clone());
    let config = Config {
        name: "UC_SUBTASKS".to_string(),
        // Two subjects, deliberately (T12 #654): the shared dispatch subject
        // (overflow — every node remains dispatchable without a score) and
        // the per-worker wildcard used by affinity placement. `>` requires a
        // further token, so the wildcard does NOT cover the bare subject —
        // both entries are required.
        subjects: vec![
            uc_grpc::server::NATS_SUBJECT_SUBTASK_EXECUTE.to_string(),
            uc_grpc::placement::PER_WORKER_SUBJECT_WILDCARD.to_string(),
        ],
        retention: RetentionPolicy::WorkQueue,
        max_age: std::time::Duration::from_secs(7 * 24 * 3600),
        duplicate_window: std::time::Duration::from_secs(120),
        ..Default::default()
    };
    let mut stream = match js.get_or_create_stream(config).await {
        Ok(stream) => stream,
        Err(e) => {
            tracing::error!(
                error = %e,
                "Failed to provision UC_SUBTASKS stream — subtask dispatch will report \
                 TransportUnavailable and requires_worker nodes stay READY until JetStream recovers"
            );
            return;
        }
    };

    // `get_or_create_stream` creates on 404 and otherwise returns the
    // EXISTING stream verbatim — it has no update path. A stream provisioned
    // before T12 (#654) therefore lists the bare subject alone, and since `>`
    // needs a further token nothing can ever land in a per-worker subject:
    // the worker's per-worker consumer bind fails, the worker declares
    // `per_worker_topic = false` forever, and affinity placement targets
    // nobody — silently, because "no affinity was warranted" and "affinity
    // is dead" look identical from the outside. Add the missing wildcard to
    // the live config rather than deleting the stream, which would drop
    // in-flight dispatch. Every other field is taken from the server, so
    // deployment-specific tuning survives.
    let live: Config = match stream.info().await {
        Ok(info) => info.config.clone(),
        Err(e) => {
            tracing::warn!(
                error = %e,
                "UC_SUBTASKS is provisioned, but its live config could not be read to \
                 confirm the per-worker subject wildcard"
            );
            return;
        }
    };
    let wildcard = uc_grpc::placement::PER_WORKER_SUBJECT_WILDCARD;
    if live.subjects.iter().any(|s| s == wildcard) {
        tracing::info!(
            "JetStream stream UC_SUBTASKS provisioned \
             (work-queue retention, 7d max_age, 120s dedup window)"
        );
        return;
    }
    let mut upgraded = live;
    upgraded.subjects.push(wildcard.to_string());
    match js.update_stream(&upgraded).await {
        Ok(_) => tracing::info!(
            subject = %wildcard,
            "JetStream stream UC_SUBTASKS upgraded in place: added the per-worker subject \
             wildcard to a pre-T12 stream — without it, no worker can bind a per-worker \
             consumer and affinity placement is inert"
        ),
        Err(e) => tracing::error!(
            error = %e,
            subject = %wildcard,
            "Failed to add the per-worker subject wildcard to the existing UC_SUBTASKS \
             stream — add it manually (the stream's subjects must list both \
             `uc.subtask.execute` and `uc.subtask.execute.w.>`); affinity placement stays \
             inactive for every worker until then"
        ),
    }
}

/// Load `uc.scheduler.yaml` (if present), wire the scheduler dispatcher,
/// add configured jobs + night window, and start the scheduler service.
///
/// Resolution order: `UC_SCHEDULER_CONFIG` env, then `./uc.scheduler.yaml`,
/// then skip (no error — scheduler stays idle). Per-job failures log a warning
/// but do not abort startup (tolerant, mirrors `index_workspace_repos`).
///
/// # Dispatcher selection
///
/// - **NATS connected** (`nats_client = Some`): wires `NatsSubmitDispatcher`,
///   which publishes cron-fires to `uc.task.submit` — the Python orchestrator's
///   consume path. This routes scheduler-created tasks through the normal
///   decompose → JetStream dispatch → worker execution chain.
/// - **No NATS** (`nats_client = None`): falls back to `EngineSubmitDispatcher`,
///   which calls `engine.submit_task` directly (insert-only, no decompose).
///   Graceful degradation for standalone/no-NATS deployments.
///
/// This must NOT block `Server::serve` — the config load is sync and fast,
/// but `start()` is async. We call it here before `Server::serve` (which is
/// the main `await` point). The `start()` call completes quickly (creates the
/// `JobScheduler` and registers jobs); actual cron-fires happen later in
/// background tasks managed by `tokio-cron-scheduler`.
async fn start_scheduler(
    engine: &LocalEngine,
    #[cfg(feature = "messaging")] nats_client: Option<async_nats::Client>,
) {
    // Wire the dispatcher. When NATS is connected, use NatsSubmitDispatcher
    // (publishes to uc.task.submit → Python orchestrator decomposes + dispatches
    // subtasks via JetStream). Otherwise fall back to EngineSubmitDispatcher
    // (engine.submit_task — insert-only, no decompose; graceful degradation).
    #[cfg(feature = "messaging")]
    {
        if let Some(client) = nats_client {
            let scheduler = engine.scheduler_service().clone();
            let dispatcher = Arc::new(uc_grpc::NatsSubmitDispatcher::new(
                client.clone(),
                scheduler,
            )) as Arc<dyn uc_engine::scheduler::ScheduleDispatcher>;
            engine.scheduler_service().set_dispatcher(dispatcher).await;
            tracing::info!(
                "Scheduler dispatcher wired: NatsSubmitDispatcher (uc.task.submit → Python orchestrator)"
            );

            // Wire the distributed lock provider so only one gateway instance
            // fires each cron tick. NatsKvLockProvider uses a NATS KV lease
            // (create-or-fail + TTL auto-release). Without this, N instances
            // would each fire → N duplicate task submissions.
            let lock_provider =
                Arc::new(uc_grpc::NatsKvLockProvider::with_random_instance_id(client))
                    as Arc<dyn uc_engine::scheduler::LockProvider>;
            engine
                .scheduler_service()
                .set_lock_provider(lock_provider)
                .await;
            tracing::info!(
                "Scheduler lock provider wired: NatsKvLockProvider (multi-instance coordination)"
            );
        } else {
            engine.init_scheduler_dispatcher().await;
            tracing::info!(
                "Scheduler dispatcher wired: EngineSubmitDispatcher (fallback, no NATS)"
            );
            // No NATS → NoOpLockProvider (default, always acquire).
            // Single-instance = no coordination needed.
        }
    }
    #[cfg(not(feature = "messaging"))]
    {
        engine.init_scheduler_dispatcher().await;
        // No messaging → NoOpLockProvider (default, always acquire).
    }

    // Resolve config path: UC_SCHEDULER_CONFIG env, then ./uc.scheduler.yaml
    let path = match std::env::var("UC_SCHEDULER_CONFIG") {
        Ok(p) if !p.is_empty() => std::path::PathBuf::from(p),
        _ => {
            let default = std::path::Path::new("uc.scheduler.yaml");
            if default.exists() {
                default.to_path_buf()
            } else {
                tracing::info!(
                    "No uc.scheduler.yaml found; scheduler stays idle (no jobs configured)"
                );
                return;
            }
        }
    };

    let file_config = match SchedulerFileConfig::load(&path) {
        Ok(c) => c,
        Err(e) => {
            tracing::warn!(
                path = %path.display(),
                error = %e,
                "Failed to load uc.scheduler.yaml; scheduler stays idle"
            );
            return;
        }
    };

    let parsed = match file_config.resolve() {
        Ok(c) => c,
        Err(e) => {
            tracing::warn!(
                path = %path.display(),
                error = %e,
                "Failed to resolve uc.scheduler.yaml; scheduler stays idle"
            );
            return;
        }
    };

    let scheduler = engine.scheduler_service();

    // Set the default night window ONLY if the user explicitly declared one
    // at the top level. When absent, no window is set → jobs fire any time
    // (opt-in, no behavior change for deploys without uc.scheduler.yaml).
    if let Some(ref nw) = parsed.default_night_window {
        if let Err(e) = scheduler.set_night_window(nw).await {
            tracing::warn!(error = %e, "Failed to set default night window");
        }
    }

    // Add each configured job
    let mut added = 0usize;
    let total = parsed.jobs.len();
    for job in &parsed.jobs {
        // The per-task night_window_start/end/timezone fields are metadata
        // stored on the ScheduledTask. The actual guard uses the service-level
        // night_window (set above from the top-level config). When no per-job
        // window is specified, use placeholder values (00:00-23:59 UTC) — the
        // service-level window (if any) is what governs dispatch.
        let default_nw = uc_types::NightWindowConfig::default_utc();
        let (nw_start, nw_end, nw_tz) = match &job.night_window {
            Some(nw) => (nw.start, nw.end, nw.timezone.clone()),
            None => (
                default_nw.start,
                default_nw.end,
                default_nw.timezone.clone(),
            ),
        };

        let task = if let Some(cron) = &job.cron_expression {
            uc_types::ScheduledTask::cron(
                job.description.clone(),
                job.project_id.clone(),
                cron.clone(),
                nw_start,
                nw_end,
                nw_tz,
            )
        } else if let Some(execute_after) = job.execute_after {
            uc_types::ScheduledTask::one_shot(
                job.description.clone(),
                job.project_id.clone(),
                execute_after,
                nw_start,
                nw_end,
                nw_tz,
            )
        } else {
            // Should not happen — resolve() validates this, but be defensive
            tracing::warn!(
                description = %job.description,
                "Job has neither cron nor execute_after (skipping)"
            );
            continue;
        };

        // Respect the enabled flag
        let mut task = task;
        task.enabled = job.enabled;
        // Thread verify_command from config → ScheduledTask → NatsSubmitDispatcher
        task.verify_command = job.verify_command.clone();

        let result = if task.is_cron() {
            scheduler.add_cron_job(task).await
        } else {
            scheduler.add_one_shot_job(task).await
        };

        match result {
            Ok(r) => {
                added += 1;
                tracing::info!(
                    task_id = %r.task_id,
                    description = %job.description,
                    "Scheduler job added"
                );
            }
            Err(e) => {
                tracing::warn!(
                    description = %job.description,
                    error = %e,
                    "Failed to add scheduler job"
                );
            }
        }
    }

    // Start the scheduler (creates JobScheduler, registers jobs, begins firing)
    if let Err(e) = scheduler.start().await {
        tracing::warn!(error = %e, "Failed to start scheduler service");
        return;
    }

    tracing::info!(
        config_path = %path.display(),
        jobs_added = added,
        jobs_total = total,
        "Scheduler service started"
    );
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    // Validate before constructing backends or starting background subscribers.
    let placement_policy = std::env::var("UC_PLACEMENT_POLICY")
        .unwrap_or_else(|_| "affinity".into())
        .parse::<uc_grpc::placement::PlacementPolicy>()?;
    tracing_subscriber::fmt()
        .with_env_filter(EnvFilter::from_default_env().add_directive("info".parse()?))
        .init();

    // Load configuration from environment
    let config = EngineConfig::from_env();

    // Create the scheduler store (PostgreSQL when UC_SCHEDULE_BACKEND=postgres,
    // else None → in-memory). Built BEFORE the engine so the store is set at
    // construction and `SchedulerService::start()` reads PG during restart
    // recovery. Mirrors create_task_backend() timing.
    let schedule_store = create_schedule_store().await;

    // Create local engine (with fallback to in-memory if storage is unavailable).
    // Storage boot races (e.g. docker-daemon restart brings the gateway up
    // before TiKV/Qdrant/PG answer) would otherwise pin the gateway to the
    // in-memory fallback forever — the fallback is never re-attempted. Retry
    // the storage-backed construction for up to ~60s before degrading.
    let mut engine = None;
    for attempt in 1..=6 {
        match LocalEngine::new_with_scheduler_store_deferred_text_index_restore(
            config.clone(),
            schedule_store.clone(),
        )
        .await
        {
            Ok(e) => {
                tracing::info!("LocalEngine created with storage backends");
                engine = Some(e);
                break;
            }
            Err(err) => {
                tracing::warn!(
                    attempt,
                    "Failed to create LocalEngine with storage: {}",
                    err
                );
                if attempt < 6 {
                    tokio::time::sleep(std::time::Duration::from_secs(10)).await;
                }
            }
        }
    }
    let engine = engine.unwrap_or_else(|| {
        tracing::warn!("Storage unavailable after retries — LocalEngine using in-memory fallback");
        LocalEngine::new_fallback()
    });

    // Create task store backend (in-memory or PostgreSQL)
    let (task_backend, event_store) = create_task_backend().await;

    // Governance plane (PR01–PR06): submissions/outbox (reliable submit),
    // work cases + mandates, policy, trigger inbox, attention and proactive
    // state. Boot recovery re-queues orphaned outbox entries and unfinished
    // submissions with their original derived task ids, so a restart cannot
    // create a second logical task. See governance_boot.rs.
    let governance = governance_boot::create_governance().await;

    // Create gRPC server, optionally with NATS integration.
    // NOTE: GrpcServer is created BEFORE start_scheduler so we can extract
    // the NATS client and pass it to the scheduler dispatcher. When NATS is
    // connected, the scheduler uses NatsSubmitDispatcher (publishes to
    // uc.task.submit → Python orchestrator decomposes + dispatches subtasks).
    // Without NATS, it falls back to EngineSubmitDispatcher (engine.submit_task).
    let grpc_server = match std::env::var("UC_NATS_URL") {
        Ok(nats_url) => {
            tracing::info!(nats_url = %nats_url, "Attempting NATS connection for TaskService");
            GrpcServer::with_nats_and_backends(engine, &nats_url, task_backend, event_store)
                .await
                .with_governance(governance.clone())
        }
        Err(_) => {
            tracing::info!(
                "No UC_NATS_URL set, TaskService running without NATS (tasks stored insert-only)"
            );
            GrpcServer::with_backends(engine, task_backend, event_store)
                .with_governance(governance.clone())
        }
    };

    // Drive the transactional outbox and answer dashboard governance requests.
    // Without this the submit path would record a submission and never publish
    // it, and every `/api/*` governance endpoint would answer 503.
    #[cfg(feature = "messaging")]
    if let Some(client) = grpc_server.nats_client() {
        uc_grpc::governance::bridge::spawn_nats_bridge(
            client,
            grpc_server.governance().clone(),
            Some(uc_grpc::governance::bridge::DispatchContext {
                task_store: grpc_server.task_store().clone(),
                event_tx: grpc_server.event_tx(),
                worker_registry: Some(grpc_server.worker_registry().clone()),
            }),
        )
        .await;
        tracing::info!(
            "Governance NATS bridge started (uc.governance.request + outbox dispatcher)"
        );
    }

    grpc_server
        .worker_registry()
        .write()
        .await
        .set_placement_policy(placement_policy);
    tracing::info!(?placement_policy, "Worker placement policy configured");

    // Provision the UC_SUBTASKS JetStream stream (T5 #641 / D4 #633 Q1):
    // stream creation is the gateway's job now — workers fail fast on their
    // durable consumer instead of creating the stream and silently falling
    // back to core NATS.
    #[cfg(feature = "messaging")]
    if let Some(client) = grpc_server.nats_client() {
        ensure_subtasks_stream(&client).await;
    }

    // Recover tasks persisted by prior runs from the backend (PG/in-memory)
    // into TaskStore's in-memory HashMap. No-op when no backend is configured.
    // ponytail: one-shot startup load; write-path (PR1) keeps PG in sync
    // going forward. Multi-gateway live-read consistency is out of scope.
    match grpc_server.load_tasks_from_backend().await {
        Ok(n) if n > 0 => tracing::info!("Recovered {} tasks from backend", n),
        Ok(_) => {}
        Err(e) => tracing::warn!("Failed to load tasks from backend: {}", e),
    }

    // Graph row tables (T2): migrations + idempotent source-A backfill (+ the
    // opt-in one-time source-B `.uc` import) ran inside setup_graph_store.
    // When UC_GRAPH_SHADOW=on, every persist_task additionally upserts the
    // graph tables (fire-and-forget) and the startup shadow-read compares the
    // row projection against the just-recovered HashMap — diffs are
    // warn-ONLY, the HashMap stays the runtime authority.
    #[cfg(feature = "storage")]
    {
        if let Some(graph_store) = setup_graph_store().await {
            if resolve_graph_shadow_choice(std::env::var("UC_GRAPH_SHADOW").ok().as_deref()) {
                grpc_server
                    .task_store()
                    .lock()
                    .await
                    .set_graph_shadow(graph_store.clone());
                let tasks = grpc_server.task_store().lock().await.list_tasks();
                let mut diff_count = 0usize;
                for task in &tasks {
                    match graph_store.shadow_diff(task).await {
                        Ok(diffs) => {
                            for d in diffs {
                                tracing::warn!(
                                    graph_id = %task.id.0,
                                    diff = %d,
                                    "Graph shadow diff (warn-only, behavior unchanged)"
                                );
                                diff_count += 1;
                            }
                        }
                        Err(e) => {
                            tracing::warn!(graph_id = %task.id.0, error = %e, "Graph shadow diff read failed")
                        }
                    }
                }
                tracing::info!(
                    tasks = tasks.len(),
                    diffs = diff_count,
                    "Graph shadow mode enabled (UC_GRAPH_SHADOW=on)"
                );
            }
        }
    }
    #[cfg(not(feature = "storage"))]
    {
        if resolve_graph_shadow_choice(std::env::var("UC_GRAPH_SHADOW").ok().as_deref()) {
            tracing::warn!(
                "UC_GRAPH_SHADOW=on but storage feature not enabled — graph shadow skipped"
            );
        }
    }

    // Load uc.scheduler.yaml (if present), wire the dispatcher, add configured
    // jobs + night window, and start the scheduler service. The config load is
    // sync and fast; start() creates the JobScheduler and returns quickly
    // (cron-fires happen in background tasks). If no uc.scheduler.yaml exists,
    // the scheduler stays idle (no-op). Failures log warnings but don't abort
    // startup.
    //
    // Extract the NATS client from the GrpcServer (if connected) so the
    // scheduler can route cron-fires through uc.task.submit. The GrpcServer
    // holds an Arc<LocalEngine> internally — engine() returns a &LocalEngine
    // reference valid for the server's lifetime.
    #[cfg(feature = "messaging")]
    start_scheduler(grpc_server.engine(), grpc_server.nats_client()).await;
    #[cfg(not(feature = "messaging"))]
    start_scheduler(grpc_server.engine()).await;

    // Start the night-window transition watcher (publishes schedule.window.opened/closed
    // to NATS when the configured window transitions inside↔outside). Only started when
    // messaging is enabled AND NATS is connected AND a night window is configured.
    // The watcher itself is a no-op (does not spawn) when no night window is set.
    //
    // A NatsKvLockProvider is passed so that in multi-instance deployments, only one
    // gateway publishes each transition event (dedup via distributed lock). The lock
    // key is per-transition (`window:{opened|closed}:{tick}`), TTL 60s.
    #[cfg(feature = "messaging")]
    {
        if let Some(nats_client) = grpc_server.nats_client() {
            let scheduler = grpc_server.engine().scheduler_service().clone();
            let lock_provider = Arc::new(uc_grpc::NatsKvLockProvider::with_random_instance_id(
                nats_client.clone(),
            )) as Arc<dyn uc_engine::scheduler::LockProvider>;
            window_watcher::start_window_watcher(scheduler, nats_client, lock_provider);
        }
    }
    // Create health reporter (marks EngineService as serving)
    let (_reporter, health_service) = health_reporter::<LocalEngine>().await;

    // Determine listen address
    let addr: SocketAddr = std::env::var("UC_GRPC_ADDR")
        .unwrap_or_else(|_| "[::]:50051".to_string())
        .parse()?;

    // Bind before any source walk. Docker's readiness probe is a TCP connect,
    // so a large text-index restore cannot make the container look dead.
    let listener = bind_gateway_listener(addr).await?;

    // CORS layer — allow dashboard origins for gRPC-Web browser requests
    // UC_CORS_MODE=dev: allow Any origins (local development only)
    // UC_CORS_ORIGINS: comma-separated list of allowed origins (production)
    // Default: restrictive (no origins allowed) — browsers block cross-origin requests
    let cors = match std::env::var("UC_CORS_MODE").as_deref() {
        Ok("dev") => {
            tracing::warn!("CORS running in dev mode — allowing any origin");
            CorsLayer::new()
                .allow_origin(Any)
                .allow_methods(Any)
                .allow_headers(Any)
        }
        _ => {
            // Production mode: only allow explicitly listed origins
            match std::env::var("UC_CORS_ORIGINS") {
                Ok(origins) if !origins.is_empty() => {
                    let allowed: Vec<_> = origins
                        .split(',')
                        .map(|o| o.trim())
                        .filter(|o| !o.is_empty())
                        .collect();
                    if allowed.is_empty() {
                        tracing::warn!(
                            "UC_CORS_ORIGINS set but no valid origins parsed; no origins allowed"
                        );
                        CorsLayer::new().allow_methods(Any).allow_headers(Any)
                    } else {
                        let parsed: Vec<_> = allowed
                            .iter()
                            .filter_map(|o| match o.parse() {
                                Ok(hv) => Some(hv),
                                Err(e) => {
                                    tracing::warn!("Invalid CORS origin '{}': {}", o, e);
                                    None
                                }
                            })
                            .collect();
                        CorsLayer::new()
                            .allow_origin(AllowOrigin::list(parsed))
                            .allow_methods(Any)
                            .allow_headers(Any)
                    }
                }
                _ => {
                    // No origins configured — restrictive by default
                    tracing::info!(
                        "No CORS origins configured; set UC_CORS_ORIGINS or UC_CORS_MODE=dev"
                    );
                    CorsLayer::new().allow_methods(Any).allow_headers(Any)
                }
            }
        }
    };

    // ── Auth interceptor (UC_DASHBOARD_TOKEN) ──────────────────────────
    // Non-empty token → wrap all 4 business services with AuthInterceptor so
    // every RPC requires `Authorization: Bearer <token>`. Empty/unset → no
    // wrapping, open access (backwards compat for dev / local). The standard
    // tonic_health service is never wrapped (kube/docker probe compatibility).
    let dashboard_token = std::env::var("UC_DASHBOARD_TOKEN")
        .unwrap_or_default()
        .trim()
        .to_string();
    let configured_worker_token = std::env::var("UC_WORKER_TOKEN")
        .unwrap_or_default()
        .trim()
        .to_string();
    let worker_token = if configured_worker_token.is_empty() {
        dashboard_token.clone()
    } else {
        configured_worker_token
    };
    // If only the worker credential is configured, use it for the business
    // plane too rather than silently exposing browser RPCs unauthenticated.
    let business_token = if dashboard_token.is_empty() {
        worker_token.clone()
    } else {
        dashboard_token
    };

    tracing::info!(
        "UltimateAgents gRPC server listening on {} (gRPC-Web enabled)",
        addr
    );

    // Realtime media gateway (Skydive-shaped full-duplex audio/video/data).
    // Bound before workspace indexing restore so sessions can connect during
    // long index warm-up. Media bind/configuration failures degrade to a
    // warning; the gRPC control plane keeps serving.
    #[cfg(feature = "media")]
    let _media_gateway = media_boot::spawn_media_gateway().await;

    // Text search is restored from source and can take minutes for a large
    // workspace. Run it only after the TCP listener is bound, then continue
    // with the configured workspace scan in the same task to avoid concurrent
    // full walks over the same checkout.
    let background_index_engine = grpc_server.engine().clone();
    tokio::spawn(async move {
        tracing::info!("Background text-index restore and workspace indexing started");
        match background_index_engine.restore_text_index().await {
            Ok(files) => tracing::info!(files, "Background text-index restore finished"),
            Err(error) => tracing::warn!(
                %error,
                "Background text-index restore failed; search will be incomplete until reindex"
            ),
        }
        index_workspace_repos(&background_index_engine).await;
        tracing::info!("Background workspace indexing finished");
    });

    let server_builder = if business_token.is_empty() && worker_token.is_empty() {
        tracing::info!(
            "gRPC auth disabled (no UC_DASHBOARD_TOKEN/UC_WORKER_TOKEN — open access)"
        );

        let (case_service, trigger_service, attention_service, proactive_service, approval_service) =
            grpc_server.clone().into_governance_services();
        let (engine_service, task_service, dashboard_service, worker_service) =
            grpc_server.into_services();

        Server::builder()
            // Accept both gRPC and gRPC-Web (HTTP/1.1) requests
            .accept_http1(true)
            .layer(cors)
            // CORS must be outermost so browser OPTIONS preflight is handled
            // before GrpcWebLayer rejects a non-gRPC-Web method.
            .layer(GrpcWebLayer::new())
            .add_service(engine_service)
            .add_service(task_service)
            .add_service(dashboard_service)
            .add_service(worker_service)
            .add_service(case_service)
            .add_service(trigger_service)
            .add_service(attention_service)
            .add_service(proactive_service)
            .add_service(approval_service)
    } else {
        tracing::info!("gRPC auth enabled (bearer tokens configured)");

        let interceptor = AuthInterceptor::new(Arc::from(business_token.as_str()));
        let worker_interceptor = AuthInterceptor::new(Arc::from(worker_token.as_str()));
        let (case_service, trigger_service, attention_service, proactive_service, approval_service) =
            grpc_server
                .clone()
                .into_intercepted_governance_services(interceptor.clone());
        let (engine_service, task_service, dashboard_service, worker_service) =
            grpc_server.into_intercepted_services_with_worker_auth(
                interceptor,
                worker_interceptor,
            );

        Server::builder()
            // Accept both gRPC and gRPC-Web (HTTP/1.1) requests
            .accept_http1(true)
            .layer(cors.clone())
            // CORS must be outermost so browser OPTIONS preflight is handled
            // before GrpcWebLayer rejects a non-gRPC-Web method.
            .layer(GrpcWebLayer::new())
            .add_service(engine_service)
            .add_service(task_service)
            .add_service(dashboard_service)
            .add_service(worker_service)
            .add_service(case_service)
            .add_service(trigger_service)
            .add_service(attention_service)
            .add_service(proactive_service)
            .add_service(approval_service)
    };

    // health_service is added unconditionally OUTSIDE the auth gate so kube /
    // docker health probes keep working without a bearer token.
    server_builder
        .add_service(health_service)
        .serve_with_incoming(TcpListenerStream::new(listener))
        .await?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4};
    use std::time::Duration;

    use tokio::net::TcpStream;
    use tokio::sync::oneshot;

    use super::*;

    #[tokio::test]
    async fn gateway_listener_accepts_connections_before_background_restore() {
        let listener =
            bind_gateway_listener(SocketAddr::V4(SocketAddrV4::new(Ipv4Addr::LOCALHOST, 0)))
                .await
                .expect("gateway listener should bind");
        let address = listener
            .local_addr()
            .expect("bound listener should expose its address");

        let (release_restore, restore_blocked) = oneshot::channel::<()>();
        let background_restore = tokio::spawn(async move {
            let _ = restore_blocked.await;
        });

        let connection = tokio::time::timeout(Duration::from_secs(1), TcpStream::connect(address))
            .await
            .expect("connection should not wait for background restore");
        assert!(
            connection.is_ok(),
            "bound gateway listener should accept TCP connections"
        );

        let _ = release_restore.send(());
        background_restore
            .await
            .expect("background restore task should finish cleanly");
    }

    // ── resolve_schedule_store_choice: env-gating matrix ────────────

    #[test]
    fn postgres_with_url_and_storage_selects_postgres() {
        let url = "postgresql://uc:uc@localhost:5432/ultimate_agents";
        assert_eq!(
            resolve_schedule_store_choice(Some("postgres"), Some(url), true),
            BackendChoice::Durable(url.to_string())
        );
    }

    #[test]
    fn postgres_without_url_warns_into_memory() {
        assert_eq!(
            resolve_schedule_store_choice(Some("postgres"), None, true),
            BackendChoice::Memory {
                reason: "UC_SCHEDULE_BACKEND=postgres but UC_DATABASE_URL not set".to_string(),
                warn: true,
            }
        );
    }

    #[test]
    fn postgres_with_empty_url_warns_into_memory() {
        assert_eq!(
            resolve_schedule_store_choice(Some("postgres"), Some(""), true),
            BackendChoice::Memory {
                reason: "UC_SCHEDULE_BACKEND=postgres but UC_DATABASE_URL not set".to_string(),
                warn: true,
            }
        );
    }

    #[test]
    fn postgres_without_storage_feature_warns_into_memory() {
        assert_eq!(
            resolve_schedule_store_choice(Some("postgres"), Some("postgresql://h/db"), false),
            BackendChoice::Memory {
                reason: "UC_SCHEDULE_BACKEND=postgres but storage feature not enabled".to_string(),
                warn: true,
            }
        );
    }

    #[test]
    fn unset_or_memory_backend_is_silent_memory() {
        for backend in [None, Some("memory"), Some("redis")] {
            match resolve_schedule_store_choice(backend, None, true) {
                BackendChoice::Memory { warn, .. } => {
                    assert!(
                        !warn,
                        "backend {backend:?} must not warn (not an explicit opt-in)"
                    );
                }
                other => panic!("backend {backend:?} must stay in-memory, got {other:?}"),
            }
        }
    }

    // ── resolve_event_store_choice: env-gating matrix ───────────────

    #[test]
    fn nats_with_url_and_messaging_selects_nats() {
        assert_eq!(
            resolve_event_store_choice(Some("nats"), Some("nats://h:4222"), true),
            BackendChoice::Durable("nats://h:4222".to_string())
        );
    }

    #[test]
    fn nats_without_or_empty_url_warns_into_memory() {
        for url in [None, Some("")] {
            assert_eq!(
                resolve_event_store_choice(Some("nats"), url, true),
                BackendChoice::Memory {
                    reason: "UC_EVENT_BACKEND=nats but UC_NATS_URL not set, \
                             falling back to in-memory event store"
                        .to_string(),
                    warn: true,
                }
            );
        }
    }

    #[test]
    fn nats_without_messaging_feature_warns_into_memory() {
        assert_eq!(
            resolve_event_store_choice(Some("nats"), Some("nats://h:4222"), false),
            BackendChoice::Memory {
                reason: "UC_EVENT_BACKEND=nats but messaging feature not enabled, \
                         using in-memory event store"
                    .to_string(),
                warn: true,
            }
        );
    }

    #[test]
    fn unset_or_memory_event_backend_is_silent_memory() {
        for backend in [None, Some("memory"), Some("redis")] {
            match resolve_event_store_choice(backend, None, true) {
                BackendChoice::Memory { warn, .. } => {
                    assert!(!warn, "event backend {backend:?} must not warn");
                }
                other => panic!("event backend {backend:?} must stay in-memory, got {other:?}"),
            }
        }
    }

    // ── resolve_task_backend_choice: env-gating matrix ──────────────

    #[test]
    fn task_postgres_with_url_and_storage_selects_postgres() {
        let url = "postgresql://uc:uc@localhost:5432/ultimate_agents";
        assert_eq!(
            resolve_task_backend_choice(Some("postgres"), Some(url), true),
            BackendChoice::Durable(url.to_string())
        );
    }

    #[test]
    fn task_postgres_without_or_empty_url_warns_into_memory() {
        for url in [None, Some("")] {
            assert_eq!(
                resolve_task_backend_choice(Some("postgres"), url, true),
                BackendChoice::Memory {
                    reason: "UC_TASK_BACKEND=postgres but UC_DATABASE_URL not set, \
                             falling back to in-memory task backend"
                        .to_string(),
                    warn: true,
                }
            );
        }
    }

    #[test]
    fn task_postgres_without_storage_feature_warns_into_memory() {
        assert_eq!(
            resolve_task_backend_choice(Some("postgres"), Some("postgresql://h/db"), false),
            BackendChoice::Memory {
                reason: "UC_TASK_BACKEND=postgres but storage feature not enabled, \
                         using in-memory"
                    .to_string(),
                warn: true,
            }
        );
    }

    #[test]
    fn unset_or_unknown_task_backend_is_silent_memory() {
        for backend in [None, Some("memory")] {
            match resolve_task_backend_choice(backend, None, true) {
                BackendChoice::Memory { warn, .. } => {
                    assert!(!warn, "task backend {backend:?} must not warn");
                }
                other => panic!("task backend {backend:?} must stay in-memory, got {other:?}"),
            }
        }
    }

    // ── resolve_graph_shadow_choice: exact "on" gate (T2, default off) ────

    #[test]
    fn graph_shadow_only_enables_on_exact_value() {
        assert!(resolve_graph_shadow_choice(Some("on")));
        for value in [
            None,
            Some(""),
            Some("OFF"),
            Some("On"),
            Some("1"),
            Some("true"),
        ] {
            assert!(
                !resolve_graph_shadow_choice(value),
                "graph shadow must stay OFF for {value:?} (default off, exact \"on\" only)"
            );
        }
    }
}
