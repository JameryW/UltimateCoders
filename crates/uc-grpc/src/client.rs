//! gRPC client implementing EngineApi via tonic.
//!
//! Connects to a remote UltimateCoders gRPC server and delegates
//! all EngineApi calls over the network.
//!
//! Also provides TaskService methods as inherent impl on GrpcEngineClient,
//! since TaskService is not part of the EngineApi trait.

use std::pin::Pin;

use futures::Stream;
use uc_types::agent::{DirListing, FileContent};
use uc_types::{
    async_trait, AgentEvent, EngineApi, EngineError, HealthStatus, IndexRequest, IndexResponse,
    MemoryEntry, MemoryKey, MemoryReadRequest, MemorySearchRequest, MemorySearchResponse,
    MemoryWriteRequest, RepoIndexState, SearchQuery, SearchResult, SearchStream, Task,
    TaskSnapshot,
};

use crate::conversions::memory_key_to_parts;
use crate::ultimate_coders::engine_service_client::EngineServiceClient;
use crate::ultimate_coders::task_service_client::TaskServiceClient;
use crate::ultimate_coders::worker_service_client::WorkerServiceClient;
use crate::ultimate_coders::*;

/// Attach a bearer token to one outgoing request.
fn request_with_token<T>(
    message: T,
    token: Option<&str>,
) -> Result<tonic::Request<T>, EngineError> {
    let mut request = tonic::Request::new(message);
    if let Some(token) = token.map(str::trim).filter(|value| !value.is_empty()) {
        let header = format!("Bearer {token}")
            .parse::<tonic::metadata::MetadataValue<tonic::metadata::Ascii>>()
            .map_err(|_| {
                EngineError::ConnectionError("worker auth token is not a valid header value".into())
            })?;
        request.metadata_mut().insert("authorization", header);
    }
    Ok(request)
}

fn env_token(name: &str) -> Option<String> {
    std::env::var(name)
        .ok()
        .map(|value| value.trim().to_string())
        .filter(|value| !value.is_empty())
}

/// Attach worker-plane authentication to one WorkerService request.
///
/// ``UC_WORKER_TOKEN`` is preferred; the dashboard token is accepted as a
/// compatibility fallback for deployments that predate the split credential.
fn worker_request_with_token<T>(
    message: T,
    token: Option<&str>,
) -> Result<tonic::Request<T>, EngineError> {
    request_with_token(message, token)
}

fn worker_request<T>(message: T) -> Result<tonic::Request<T>, EngineError> {
    let token = env_token("UC_WORKER_TOKEN").or_else(|| env_token("UC_DASHBOARD_TOKEN"));
    worker_request_with_token(message, token.as_deref())
}

/// Attach business-plane authentication to EngineService/TaskService calls.
///
/// The Python Orchestrator uses these clients for health checks, snapshots and
/// recovery while the Gateway is protected by `UC_DASHBOARD_TOKEN`. Without
/// this header every such call fails with "missing Authorization header" and
/// the consumer cannot report a usable snapshot.
fn dashboard_request_with_token<T>(
    message: T,
    token: Option<&str>,
) -> Result<tonic::Request<T>, EngineError> {
    request_with_token(message, token)
}

fn dashboard_request<T>(message: T) -> Result<tonic::Request<T>, EngineError> {
    let token = env_token("UC_DASHBOARD_TOKEN").or_else(|| env_token("UC_WORKER_TOKEN"));
    dashboard_request_with_token(message, token.as_deref())
}

/// Stream type returned by `watch_task`.
type TaskEventStream = Pin<Box<dyn Stream<Item = AgentEvent> + Send>>;

/// gRPC client that implements EngineApi by calling a remote server.
///
/// Also holds a `TaskServiceClient` for TaskService RPCs (submit_task,
/// get_task, list_tasks, watch_task, pause_task, resume_task).
///
/// And a `WorkerServiceClient` for WorkerService RPCs (register_worker,
/// worker_heartbeat, deregister_worker).
pub struct GrpcEngineClient {
    inner: EngineServiceClient<tonic::transport::Channel>,
    task_client: TaskServiceClient<tonic::transport::Channel>,
    worker_client: WorkerServiceClient<tonic::transport::Channel>,
}

impl GrpcEngineClient {
    /// Connect to a remote gRPC server.
    pub async fn connect(endpoint: &str) -> Result<Self, EngineError> {
        let channel = tonic::transport::Channel::from_shared(endpoint.to_string())
            .map_err(|e| EngineError::ConnectionError(format!("Invalid endpoint: {}", e)))?
            .connect()
            .await
            .map_err(|e| EngineError::ConnectionError(format!("Connection failed: {}", e)))?;
        Ok(Self::from_channel(channel))
    }

    /// Create a client from an already-connected channel.
    pub fn from_channel(channel: tonic::transport::Channel) -> Self {
        Self {
            inner: EngineServiceClient::new(channel.clone()),
            task_client: TaskServiceClient::new(channel.clone()),
            worker_client: WorkerServiceClient::new(channel),
        }
    }

    // ── TaskService methods ──────────────────────────────────
    //
    // These are inherent methods on GrpcEngineClient, NOT trait impl methods.
    // TaskService is a server-side orchestration concern and does not belong
    // in the EngineApi trait. The PyO3 bridge will need a separate design
    // (either extending EngineApi or adding a TaskClient trait) to expose
    // these to Python.

    /// Submit a new task for orchestration.
    pub async fn submit_task(
        &self,
        description: &str,
        project_id: &str,
    ) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = SubmitTaskRequest {
            description: description.to_string(),
            project_id: project_id.to_string(),
            // Submission identity is optional: absent means "derive one from the
            // principal + project + request text", which is still replay-safe.
            ..Default::default()
        };
        let response = client
            .submit_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    /// Get a task by ID.
    pub async fn get_task(&self, task_id: &str) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = GetTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .get_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    /// List all tasks.
    pub async fn list_tasks(&self) -> Result<Vec<Task>, EngineError> {
        let mut client = self.task_client.clone();
        let req = ListTasksRequest {};
        let response = client
            .list_tasks(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response
            .into_inner()
            .tasks
            .into_iter()
            .map(Into::into)
            .collect())
    }

    /// Watch a task for real-time events (server-streaming).
    ///
    /// Returns a stream of `AgentEvent` items. If `task_id` is empty,
    /// watches all tasks. Stream errors are logged and skipped.
    pub async fn watch_task(&self, task_id: &str) -> Result<TaskEventStream, EngineError> {
        let mut client = self.task_client.clone();
        let req = WatchTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .watch_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let stream = response.into_inner();
        use futures::StreamExt;
        let mapped = stream.filter_map(|event_result| async move {
            match event_result {
                Ok(proto_event) => Some(AgentEvent::from(proto_event)),
                Err(status) => {
                    tracing::warn!(
                        code = ?status.code(),
                        message = %status.message(),
                        "WatchTask stream error — event dropped"
                    );
                    None
                }
            }
        });
        Ok(Box::pin(mapped))
    }

    /// Pause a running task.
    pub async fn pause_task(&self, task_id: &str) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = PauseTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .pause_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    /// Resume a paused task.
    pub async fn resume_task(&self, task_id: &str) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = ResumeTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .resume_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    /// Create a checkpoint (snapshot) of a task's current state.
    /// Returns the snapshot id.
    pub async fn create_checkpoint(&self, task_id: &str) -> Result<String, EngineError> {
        let mut client = self.task_client.clone();
        let req = CreateCheckpointRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .create_checkpoint(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        if !resp.success {
            return Err(EngineError::TaskError(
                resp.error
                    .unwrap_or_else(|| "checkpoint failed".to_string()),
            ));
        }
        Ok(resp.snapshot_id)
    }

    /// Recover a task's state from the latest snapshot + event replay.
    pub async fn recover_task(&self, task_id: &str) -> Result<TaskSnapshot, EngineError> {
        let mut client = self.task_client.clone();
        let req = RecoverTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .recover_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        if !resp.success {
            return Err(EngineError::TaskError(
                resp.error.unwrap_or_else(|| "recover failed".to_string()),
            ));
        }
        let proto = resp
            .snapshot
            .ok_or_else(|| EngineError::InternalError("recover returned no snapshot".into()))?;
        Ok(TaskSnapshot {
            task_id: proto.task_id,
            status: proto.status,
            subtasks: proto
                .subtasks
                .into_iter()
                .map(|s| uc_types::SubtaskSnapshot {
                    subtask_id: s.subtask_id,
                    status: s.status,
                    assigned_worker: s.assigned_worker,
                    result_summary: s.result_summary,
                })
                .collect(),
            last_event_offset: proto.last_event_offset,
            timestamp: proto.timestamp,
        })
    }

    /// T9 #651 / D9 #646 — request a merge-barrier grant for `graph_id`.
    /// Returns the gateway decision (granted + deterministic key); never
    /// errors on refusal — a refused merge is a normal gate outcome.
    pub async fn issue_merge_grant(
        &self,
        graph_id: &str,
    ) -> Result<uc_types::MergeGrantDecision, EngineError> {
        let mut client = self.task_client.clone();
        let req = IssueMergeGrantRequest {
            graph_id: graph_id.to_string(),
        };
        let response = client
            .issue_merge_grant(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        Ok(uc_types::MergeGrantDecision {
            granted: resp.granted,
            merge_idempotency_key: resp.merge_idempotency_key,
            idempotent_replay: resp.idempotent_replay,
            error: resp.error.unwrap_or_default(),
        })
    }

    /// T9 #651 / D9 #646 — report the merge outcome carrying the grant key.
    /// Unknown/superseded key → `accepted=false` (stale aggregation loses).
    pub async fn report_merge_outcome(
        &self,
        graph_id: &str,
        merge_idempotency_key: &str,
        outcome: &uc_types::MergeOutcomeReport,
    ) -> Result<uc_types::MergeReportDecision, EngineError> {
        let mut client = self.task_client.clone();
        let req = ReportMergeOutcomeRequest {
            graph_id: graph_id.to_string(),
            merge_idempotency_key: merge_idempotency_key.to_string(),
            status: outcome.status.clone(),
            merged_branches: outcome.merged_branches.clone(),
            conflict_branches: outcome.conflict_branches.clone(),
            push_status: outcome.push_status.clone(),
        };
        let response = client
            .report_merge_outcome(req)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        Ok(uc_types::MergeReportDecision {
            accepted: resp.accepted,
            idempotent_replay: resp.idempotent_replay,
        })
    }
}

fn from_status(status: tonic::Status) -> EngineError {
    use tonic::Code::*;
    match status.code() {
        NotFound => EngineError::NotFound(status.message().to_string()),
        DeadlineExceeded => EngineError::TimeoutError(status.message().to_string()),
        Unavailable => EngineError::ConnectionError(status.message().to_string()),
        ResourceExhausted => {
            // Try to parse "retry after Ns" from message
            let msg = status.message();
            EngineError::RateLimited(
                msg.split("retry after ")
                    .nth(1)
                    .and_then(|s| s.trim_end_matches('s').parse().ok())
                    .unwrap_or(0),
            )
        }
        Aborted => EngineError::ConflictError {
            path: String::new(),
            details: status.message().to_string(),
        },
        InvalidArgument => EngineError::ConfigError(status.message().to_string()),
        PermissionDenied => EngineError::SandboxError(status.message().to_string()),
        FailedPrecondition => EngineError::TaskError(status.message().to_string()),
        _ => EngineError::InternalError(status.message().to_string()),
    }
}

// ── WorkerService methods ─────────────────────────────────────

impl GrpcEngineClient {
    /// Register this worker with the gateway.
    ///
    /// `metadata` is an optional JSON blob (hostname, pid, compose project,
    /// …) stored by the registry and echoed back in `WorkerProto.metadata`
    /// for cross-host observability.
    ///
    /// `contract_version` is the execution-contract handshake (T1 #637):
    /// the gateway refuses a non-empty mismatch and treats empty (legacy
    /// callers) as accepted-but-not-dispatchable. New workers should pass
    /// [`uc_types::CONTRACT_VERSION`].
    ///
    /// `projects` is the worker's execution scopes (T8 #650 / D8 #645).
    /// Empty = OPEN worker (serves any scope); non-empty = only tasks whose
    /// project_id is listed. The gateway normalizes (trims, drops blanks,
    /// dedupes) on arrival.
    pub async fn register_worker(
        &self,
        worker_id: &str,
        capabilities: &[String],
        max_capacity: u32,
        metadata: Option<&str>,
        contract_version: Option<&str>,
        projects: &[String],
    ) -> Result<bool, EngineError> {
        let request = worker_request(RegisterWorkerRequest {
            worker_id: worker_id.to_string(),
            capabilities: capabilities.to_vec(),
            max_capacity,
            metadata: metadata.unwrap_or_default().to_string(),
            contract_version: contract_version.unwrap_or_default().to_string(),
            projects: projects.to_vec(),
        })?;
        match self.worker_client.clone().register_worker(request).await {
            Ok(response) => {
                let inner = response.into_inner();
                if inner.success {
                    tracing::info!(worker_id = %worker_id, "Worker registered with gateway");
                } else {
                    tracing::warn!(
                        worker_id = %worker_id,
                        error = ?inner.error,
                        "Worker registration failed"
                    );
                }
                Ok(inner.success)
            }
            Err(status) => {
                tracing::warn!(worker_id = %worker_id, error = %status, "Worker registration RPC failed");
                Err(from_status(status))
            }
        }
    }

    /// Send a heartbeat to the gateway.
    ///
    /// `contract_version` re-asserts the handshake each tick (T1 #637);
    /// legacy callers may pass `None` (wire default empty).
    ///
    /// `recent_files` / `per_worker_topic` are the placement signals
    /// (T12 #654 / D12 #649): the bounded recent-files summary that feeds
    /// the file-affinity dimension, and whether this worker bound its own
    /// durable consumer on `uc.subtask.execute.w.{worker_id}`. Callers that
    /// predate T12 pass nothing and are never targeted by affinity.
    pub async fn worker_heartbeat(
        &self,
        worker_id: &str,
        current_load: u32,
        contract_version: Option<&str>,
        recent_files: &[String],
        per_worker_topic: bool,
    ) -> Result<bool, EngineError> {
        let request = worker_request(WorkerHeartbeatRequest {
            worker_id: worker_id.to_string(),
            current_load,
            contract_version: contract_version.unwrap_or_default().to_string(),
            recent_files: recent_files.to_vec(),
            per_worker_topic,
        })?;
        match self.worker_client.clone().worker_heartbeat(request).await {
            Ok(response) => Ok(response.into_inner().accepted),
            Err(status) => {
                tracing::debug!(worker_id = %worker_id, error = %status, "Worker heartbeat failed");
                Err(from_status(status))
            }
        }
    }

    /// Deregister this worker from the gateway (graceful shutdown).
    pub async fn deregister_worker(&self, worker_id: &str) -> Result<bool, EngineError> {
        let request = worker_request(DeregisterWorkerRequest {
            worker_id: worker_id.to_string(),
        })?;
        match self.worker_client.clone().deregister_worker(request).await {
            Ok(response) => {
                let inner = response.into_inner();
                tracing::info!(worker_id = %worker_id, success = inner.success, "Worker deregistered");
                Ok(inner.success)
            }
            Err(status) => {
                tracing::warn!(worker_id = %worker_id, error = %status, "Worker deregistration failed");
                Err(from_status(status))
            }
        }
    }
}

#[async_trait]
impl EngineApi for GrpcEngineClient {
    async fn search(&self, query: SearchQuery) -> Result<SearchResult, EngineError> {
        let mut client = self.inner.clone();
        let req = SearchRequest {
            query: query.query,
            modes: query
                .modes
                .iter()
                .map(|m| match m {
                    uc_types::SearchMode::Text => "text".to_string(),
                    uc_types::SearchMode::Semantic => "semantic".to_string(),
                    uc_types::SearchMode::Ast => "ast".to_string(),
                    uc_types::SearchMode::Hybrid => "hybrid".to_string(),
                })
                .collect(),
            repo_ids: query.repo_ids,
            languages: query.languages,
            path_patterns: query.path_patterns,
            max_results: query.max_results,
        };
        let response = client
            .search(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn index_repo(&self, request: IndexRequest) -> Result<IndexResponse, EngineError> {
        let mut client = self.inner.clone();
        let req = IndexRepoRequest {
            repo_id: request.repo.repo_id,
            remote_url: request.repo.remote_url,
            default_branch: request.repo.default_branch,
            local_path: request.repo.local_path,
            force_full: request.force_full,
            workspace_id: request.repo.workspace_id,
        };
        let response = client
            .index_repo(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn get_index_state(&self, repo_id: &str) -> Result<RepoIndexState, EngineError> {
        let mut client = self.inner.clone();
        let req = GetIndexStateRequest {
            repo_id: repo_id.to_string(),
        };
        let response = client
            .get_index_state(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn remove_index(&self, repo_id: &str) -> Result<(), EngineError> {
        let mut client = self.inner.clone();
        let req = RemoveIndexRequest {
            repo_id: repo_id.to_string(),
        };
        client
            .remove_index(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(())
    }

    async fn read_memory(
        &self,
        request: MemoryReadRequest,
    ) -> Result<Option<MemoryEntry>, EngineError> {
        let mut client = self.inner.clone();
        let (key_scope, task_id, project_id, key) = memory_key_to_parts(&request.key);
        let req = ReadMemoryRequest {
            key_scope: key_scope.to_string(),
            task_id: task_id.to_string(),
            project_id: project_id.to_string(),
            key: key.to_string(),
            include_semantic: request.include_semantic,
        };
        let response = client
            .read_memory(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().entry.map(Into::into))
    }

    async fn write_memory(&self, request: MemoryWriteRequest) -> Result<MemoryEntry, EngineError> {
        let mut client = self.inner.clone();
        let (key_scope, task_id, project_id, key) = memory_key_to_parts(&request.key);
        let (content_type, content, language, file_path, uri, description) = match &request.content
        {
            uc_types::MemoryContent::Text(s) => {
                ("text".to_string(), s.clone(), None, None, None, None)
            }
            uc_types::MemoryContent::Structured(v) => (
                "structured".to_string(),
                v.to_string(),
                None,
                None,
                None,
                None,
            ),
            uc_types::MemoryContent::Code {
                language: lang,
                code,
            } => (
                "code".to_string(),
                code.clone(),
                Some(lang.clone()),
                None,
                None,
                None,
            ),
            uc_types::MemoryContent::Diff {
                file_path: fp,
                diff,
            } => (
                "diff".to_string(),
                diff.clone(),
                None,
                Some(fp.clone()),
                None,
                None,
            ),
            uc_types::MemoryContent::Reference {
                uri: u,
                description: d,
            } => (
                "reference".to_string(),
                String::new(),
                None,
                None,
                Some(u.clone()),
                Some(d.clone()),
            ),
        };
        let req = WriteMemoryRequest {
            key_scope: key_scope.to_string(),
            task_id: task_id.to_string(),
            project_id: project_id.to_string(),
            key: key.to_string(),
            content_type,
            content,
            source_agent: request.metadata.source_agent,
            importance: request.metadata.importance,
            tags: request.metadata.tags,
            language,
            file_path,
            uri,
            description,
            version: None,
        };
        let response = client
            .write_memory(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn replay_memory_write(
        &self,
        request: MemoryWriteRequest,
    ) -> Result<uc_types::memory::MemoryReplayResult, EngineError> {
        let mut client = self.inner.clone();
        let (key_scope, task_id, project_id, key) = memory_key_to_parts(&request.key);
        let (content_type, content, language, file_path, uri, description) = match &request.content
        {
            uc_types::MemoryContent::Text(s) => {
                ("text".to_string(), s.clone(), None, None, None, None)
            }
            uc_types::MemoryContent::Structured(v) => (
                "structured".to_string(),
                v.to_string(),
                None,
                None,
                None,
                None,
            ),
            uc_types::MemoryContent::Code {
                language: lang,
                code,
            } => (
                "code".to_string(),
                code.clone(),
                Some(lang.clone()),
                None,
                None,
                None,
            ),
            uc_types::MemoryContent::Diff {
                file_path: fp,
                diff,
            } => (
                "diff".to_string(),
                diff.clone(),
                None,
                Some(fp.clone()),
                None,
                None,
            ),
            uc_types::MemoryContent::Reference {
                uri: u,
                description: d,
            } => (
                "reference".to_string(),
                String::new(),
                None,
                None,
                Some(u.clone()),
                Some(d.clone()),
            ),
        };
        let req = ReplayMemoryWriteRequest {
            key_scope: key_scope.to_string(),
            task_id: task_id.to_string(),
            project_id: project_id.to_string(),
            key: key.to_string(),
            content_type,
            content,
            source_agent: request.metadata.source_agent.clone(),
            importance: request.metadata.importance,
            tags: request.metadata.tags.clone(),
            language,
            file_path,
            uri,
            description,
            version: request.version.unwrap_or(0),
        };
        let response = client
            .replay_memory_write(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let inner = response.into_inner();
        Ok(uc_types::memory::MemoryReplayResult {
            entry: inner.entry.map(Into::into).unwrap_or_else(|| {
                // Should not happen — server always returns an entry.
                uc_types::MemoryEntry {
                    id: uc_types::MemoryId::new(),
                    key: request.key,
                    content: uc_types::MemoryContent::Text(String::new()),
                    metadata: request.metadata,
                    created_at: chrono::Utc::now(),
                    updated_at: chrono::Utc::now(),
                    version: 0,
                }
            }),
            applied: inner.applied,
        })
    }

    async fn delete_memory(&self, key: &MemoryKey) -> Result<(), EngineError> {
        let mut client = self.inner.clone();
        let (key_scope, task_id, project_id, k) = memory_key_to_parts(key);
        let req = DeleteMemoryRequest {
            key_scope: key_scope.to_string(),
            task_id: task_id.to_string(),
            project_id: project_id.to_string(),
            key: k.to_string(),
        };
        client
            .delete_memory(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(())
    }

    async fn search_memory(
        &self,
        request: MemorySearchRequest,
    ) -> Result<MemorySearchResponse, EngineError> {
        let mut client = self.inner.clone();
        let (scope_type, project_id) = match &request.scope {
            uc_types::MemorySearchScope::Project { project_id } => {
                ("project".to_string(), project_id.clone())
            }
            uc_types::MemorySearchScope::Global => ("global".to_string(), String::new()),
            uc_types::MemorySearchScope::All => ("all".to_string(), String::new()),
        };
        let req = SearchMemoryRequest {
            query: request.query,
            scope_type,
            project_id,
            max_results: request.max_results,
            min_score: request.min_score,
        };
        let response = client
            .search_memory(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn health(&self) -> Result<HealthStatus, EngineError> {
        let mut client = self.inner.clone();
        let req = HealthRequest {};
        let response = client
            .health(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn batch_write_memory(
        &self,
        requests: Vec<MemoryWriteRequest>,
    ) -> Result<Vec<MemoryEntry>, EngineError> {
        let mut client = self.inner.clone();
        let proto_requests: Vec<WriteMemoryRequest> = requests
            .iter()
            .map(|r| {
                let (key_scope, task_id, project_id, key) = memory_key_to_parts(&r.key);
                let (content_type, content, language, file_path, uri, description) =
                    match &r.content {
                        uc_types::MemoryContent::Text(s) => {
                            ("text".to_string(), s.clone(), None, None, None, None)
                        }
                        uc_types::MemoryContent::Structured(v) => (
                            "structured".to_string(),
                            v.to_string(),
                            None,
                            None,
                            None,
                            None,
                        ),
                        uc_types::MemoryContent::Code {
                            language: lang,
                            code,
                        } => (
                            "code".to_string(),
                            code.clone(),
                            Some(lang.clone()),
                            None,
                            None,
                            None,
                        ),
                        uc_types::MemoryContent::Diff {
                            file_path: fp,
                            diff,
                        } => (
                            "diff".to_string(),
                            diff.clone(),
                            None,
                            Some(fp.clone()),
                            None,
                            None,
                        ),
                        uc_types::MemoryContent::Reference {
                            uri: u,
                            description: d,
                        } => (
                            "reference".to_string(),
                            String::new(),
                            None,
                            None,
                            Some(u.clone()),
                            Some(d.clone()),
                        ),
                    };
                WriteMemoryRequest {
                    key_scope: key_scope.to_string(),
                    task_id: task_id.to_string(),
                    project_id: project_id.to_string(),
                    key: key.to_string(),
                    content_type,
                    content,
                    source_agent: r.metadata.source_agent.clone(),
                    importance: r.metadata.importance,
                    tags: r.metadata.tags.clone(),
                    language,
                    file_path,
                    uri,
                    description,
                    version: r.version,
                }
            })
            .collect();
        let req = BatchWriteMemoryRequest {
            requests: proto_requests,
        };
        let response = client
            .batch_write_memory(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response
            .into_inner()
            .entries
            .into_iter()
            .map(Into::into)
            .collect())
    }

    async fn list_repos(
        &self,
        workspace_id: Option<&str>,
    ) -> Result<Vec<RepoIndexState>, EngineError> {
        let mut client = self.inner.clone();
        let req = ListReposRequest {
            workspace_id: workspace_id.map(|s| s.to_string()),
        };
        let response = client
            .list_repos(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response
            .into_inner()
            .repos
            .into_iter()
            .map(Into::into)
            .collect())
    }

    async fn list_dir(&self, repo_id: &str, path: &str) -> Result<DirListing, EngineError> {
        let mut client = self.inner.clone();
        let req = ListDirRequest {
            repo_id: repo_id.to_string(),
            path: path.to_string(),
        };
        let response = client
            .list_dir(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn get_file(&self, repo_id: &str, path: &str) -> Result<FileContent, EngineError> {
        let mut client = self.inner.clone();
        let req = GetFileRequest {
            repo_id: repo_id.to_string(),
            path: path.to_string(),
        };
        let response = client
            .get_file(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response.into_inner().into())
    }

    async fn search_stream(&self, query: SearchQuery) -> Result<SearchStream, EngineError> {
        let mut client = self.inner.clone();
        let req = SearchStreamRequest {
            query: query.query,
            modes: query
                .modes
                .iter()
                .map(|m| match m {
                    uc_types::SearchMode::Text => "text".to_string(),
                    uc_types::SearchMode::Semantic => "semantic".to_string(),
                    uc_types::SearchMode::Ast => "ast".to_string(),
                    uc_types::SearchMode::Hybrid => "hybrid".to_string(),
                })
                .collect(),
            repo_ids: query.repo_ids,
            languages: query.languages,
            path_patterns: query.path_patterns,
            max_results: query.max_results,
        };
        let response = client
            .search_stream(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let stream = response.into_inner();
        use futures::StreamExt;
        let mapped = stream.map(|item_result| match item_result {
            Ok(proto_item) => SearchResult {
                items: vec![proto_item.into()],
            },
            Err(status) => {
                // On stream error, produce an empty result.
                // The caller should check for errors via the stream's error state.
                let _ = from_status(status);
                SearchResult { items: vec![] }
            }
        });
        Ok(Box::pin(mapped))
    }

    async fn submit_task(
        &self,
        description: String,
        project_id: String,
    ) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = SubmitTaskRequest {
            description,
            project_id,
            ..Default::default()
        };
        let response = client
            .submit_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        if !resp.success {
            return Err(EngineError::TaskError(
                resp.error
                    .unwrap_or_else(|| "Unknown task submission error".to_string()),
            ));
        }
        // The SubmitTaskResponse doesn't contain a full TaskProto in all cases,
        // so we fetch the task by ID to get the complete object.
        self.get_task(&resp.task_id).await
    }

    async fn get_task(&self, task_id: &str) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = GetTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .get_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        match resp.task {
            Some(task_proto) => Ok(task_proto.into()),
            None => Err(EngineError::NotFound(format!("Task {} not found", task_id))),
        }
    }

    async fn list_tasks(&self) -> Result<Vec<Task>, EngineError> {
        let mut client = self.task_client.clone();
        let req = ListTasksRequest {};
        let response = client
            .list_tasks(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        Ok(response
            .into_inner()
            .tasks
            .into_iter()
            .map(Into::into)
            .collect())
    }

    async fn pause_task(&self, task_id: &str) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = PauseTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .pause_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        if !resp.success {
            return Err(EngineError::TaskError(
                resp.error
                    .unwrap_or_else(|| "Unknown pause error".to_string()),
            ));
        }
        // Fetch the updated task to return the complete object
        self.get_task(task_id).await
    }

    async fn resume_task(&self, task_id: &str) -> Result<Task, EngineError> {
        let mut client = self.task_client.clone();
        let req = ResumeTaskRequest {
            task_id: task_id.to_string(),
        };
        let response = client
            .resume_task(dashboard_request(req)?)
            .await
            .map_err(from_status)?;
        let resp = response.into_inner();
        if !resp.success {
            return Err(EngineError::TaskError(
                resp.error
                    .unwrap_or_else(|| "Unknown resume error".to_string()),
            ));
        }
        // Fetch the updated task to return the complete object
        self.get_task(task_id).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tonic::Status;

    #[test]
    fn from_status_not_found() {
        let status = Status::not_found("repo not found");
        let err = from_status(status);
        assert!(matches!(err, EngineError::NotFound(_)));
    }

    #[test]
    fn from_status_unavailable() {
        let status = Status::unavailable("connection refused");
        let err = from_status(status);
        assert!(matches!(err, EngineError::ConnectionError(_)));
    }

    #[test]
    fn from_status_deadline_exceeded() {
        let status = Status::deadline_exceeded("30s");
        let err = from_status(status);
        assert!(matches!(err, EngineError::TimeoutError(_)));
    }

    #[test]
    fn from_status_resource_exhausted() {
        let status = Status::resource_exhausted("retry after 5s");
        let err = from_status(status);
        assert!(matches!(err, EngineError::RateLimited(5)));
    }

    #[test]
    fn from_status_aborted() {
        let status = Status::aborted("conflict in src/main.rs");
        let err = from_status(status);
        assert!(matches!(err, EngineError::ConflictError { .. }));
    }

    #[test]
    fn worker_request_adds_bearer_when_token_is_configured() {
        let request = worker_request_with_token((), Some("worker-secret")).expect("request");
        assert_eq!(
            request.metadata().get("authorization").unwrap(),
            "Bearer worker-secret"
        );
    }

    #[test]
    fn worker_request_omits_auth_for_empty_token() {
        let request = worker_request_with_token((), Some("   ")).expect("request");
        assert!(request.metadata().get("authorization").is_none());
    }

    #[test]
    fn worker_request_rejects_a_header_injection_token() {
        let error = worker_request_with_token((), Some("bad\r\nx-injected: yes"))
            .expect_err("invalid metadata must fail closed");
        assert!(matches!(error, EngineError::ConnectionError(_)));
    }

    #[test]
    fn dashboard_request_adds_bearer_when_token_is_configured() {
        let request = dashboard_request_with_token((), Some("dashboard-secret")).expect("request");
        assert_eq!(
            request.metadata().get("authorization").unwrap(),
            "Bearer dashboard-secret"
        );
    }

    #[test]
    fn dashboard_request_omits_auth_for_empty_token() {
        let request = dashboard_request_with_token((), Some("   ")).expect("request");
        assert!(request.metadata().get("authorization").is_none());
    }
}
