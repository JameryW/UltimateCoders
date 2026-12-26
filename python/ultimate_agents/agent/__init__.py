"""Agent subsystem — Worker, Sandbox, Conflict Detection, Aggregation."""

from ultimate_agents.agent.aggregator import AggregatedResult, AggregationStatus, ResultAggregator
from ultimate_agents.agent.conflict import (
    ConflictDetector,
    ConflictInfo,
    ConflictResolver,
    ConflictResult,
    EditIntent,
    EditType,
    MergeResult,
    ResolutionTier,
)
from ultimate_agents.agent.distributed_conflict import (
    DistributedConflictDetector,
    MergeVerifier,
)
from ultimate_agents.agent.sandbox import AgentOutput, SandboxConfig, SandboxManager
from ultimate_agents.agent.state_sync import (
    ContextInjector,
    FileChangeEvent,
    FileChangeEventType,
    SubtaskContext,
    WorkspaceState,
    WorkspaceStateMachine,
)
from ultimate_agents.agent.types import (
    ChangeType,
    DispatchMode,
    FileChange,
    OrchestratorConfig,
    Subtask,
    SubtaskResult,
    SubtaskStatus,
    Task,
    TaskStatus,
    WorkerInfo,
)
from ultimate_agents.agent.worker import Worker
from ultimate_agents.agent.workspace import WorkspaceHandle, WorkspaceManager

__all__ = [
    # Aggregation
    "AggregatedResult",
    "AggregationStatus",
    "ResultAggregator",
    # Conflict
    "ConflictDetector",
    "ConflictInfo",
    "ConflictResolver",
    "ConflictResult",
    "EditIntent",
    "EditType",
    "MergeResult",
    "ResolutionTier",
    # Distributed Conflict
    "DistributedConflictDetector",
    "MergeVerifier",
    # Sandbox
    "AgentOutput",
    "SandboxConfig",
    "SandboxManager",
    # State Sync
    "ContextInjector",
    "FileChangeEvent",
    "FileChangeEventType",
    "SubtaskContext",
    "WorkspaceState",
    "WorkspaceStateMachine",
    # Types
    "ChangeType",
    "DispatchMode",
    "FileChange",
    "OrchestratorConfig",
    "Subtask",
    "SubtaskResult",
    "SubtaskStatus",
    "Task",
    "TaskStatus",
    "WorkerInfo",
    # Worker
    "Worker",
    # Workspace
    "WorkspaceHandle",
    "WorkspaceManager",
]
