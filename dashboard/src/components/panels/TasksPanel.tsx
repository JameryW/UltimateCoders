import { useState, useEffect, useRef, useMemo } from "react";
import { Card, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { taskListProgressChip } from "@/lib/taskProgress";
import { cn, truncate, shortId, statusBadgeClass } from "@/lib/utils";

// ponytail: format task duration from created_at to now/completed_at
function formatTaskDuration(createdAt: string, completedAt?: string): string {
  const start = new Date(createdAt).getTime();
  if (isNaN(start)) return "";
  const end = completedAt ? new Date(completedAt).getTime() : Date.now();
  if (isNaN(end)) return "";
  const diffMs = end - start;
  if (diffMs < 0) return "";
  if (diffMs < 60_000) return `${Math.round(diffMs / 1000)}s`;
  const m = Math.floor(diffMs / 60_000);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

type SortKey = "time" | "status" | "duration";

function sortTasks(tasks: TaskSummary[], sort: SortKey): TaskSummary[] {
  const sorted = [...tasks];
  switch (sort) {
    case "status": {
      // in_progress first, then submitted, paused, completed, failed
      const rank: Record<string, number> = { in_progress: 0, submitted: 1, assigned: 2, paused: 3, completed: 4, failed: 5 };
      sorted.sort((a, b) => (rank[a.status] ?? 9) - (rank[b.status] ?? 9));
      break;
    }
    case "duration": {
      const now = Date.now();
      sorted.sort((a, b) => {
        const da = now - new Date(a.created_at).getTime();
        const db = now - new Date(b.created_at).getTime();
        return db - da; // longest first
      });
      break;
    }
    default: // time — newest first (already default order)
      break;
  }
  return sorted;
}
import { showToast } from "@/components/ui/toast";
import { TaskDetail } from "@/components/panels/TaskDetail";
import type { FileBrowserNavigateEvent } from "@/components/panels/FileBrowser";
import type { GrpcSubmitResult } from "@/hooks/useGrpcWeb";
import { AGENT_MODES } from "@/lib/agentKinds";
import type { TasksData, TaskEvent, SubtaskSummary, TaskSummary } from "@/types/dashboard";

function statusBorderClass(status: string): string {
  switch (status) {
    case "completed": return "terminal-task-status-completed";
    case "failed": return "terminal-task-status-failed";
    case "paused": return "terminal-task-status-paused";
    case "in_progress":
    case "running":
    case "assigned":
      return "terminal-task-status-in_progress";
    default: return "terminal-task-status-default";
  }
}

interface TasksPanelProps {
  data: TasksData;
  interactionLog: Record<string, TaskEvent[]>;
  onFlush?: () => void;
  onPauseTask?: (taskId: string) => void;
  onResumeTask?: (taskId: string) => void;
  onCancelTask?: (taskId: string) => void;
  stale?: boolean;
  highlightTaskId?: string | null;
  onHighlightShown?: () => void;
  onNavigateFile?: (nav: FileBrowserNavigateEvent) => void;
  grpcSubmitTask?: (description: string, projectId: string, agentKind?: string) => Promise<GrpcSubmitResult>;
  onTaskCreated?: (taskId: string) => void;
  onOptimisticAdd?: (taskId: string, description: string, projectId: string, subtaskCount: number, subtasks?: SubtaskSummary[]) => void;
  onSelectTask?: (taskId: string) => void;
  selectedTaskId?: string | null;
  showInlineDetail?: boolean;
}

export function TasksPanel({ data, interactionLog, onFlush, onPauseTask, onResumeTask, onCancelTask, stale, highlightTaskId, onHighlightShown, onNavigateFile, grpcSubmitTask, onTaskCreated, onOptimisticAdd, onSelectTask, selectedTaskId, showInlineDetail = true }: TasksPanelProps) {
  const [expandedTaskId, setExpandedTaskId] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<string | null>(null);
  const [projectFilter, setProjectFilter] = useState<string | null>(null);
  const [sortKey, setSortKey] = useState<SortKey>("time");
  const [search, setSearch] = useState("");
  const [submitDesc, setSubmitDesc] = useState("");
  const [submitProj, setSubmitProj] = useState("");
  const [submitKind, setSubmitKind] = useState<string>("coding");
  const [submitting, setSubmitting] = useState(false);
  const highlightRef = useRef<HTMLLIElement>(null);

  // ponytail: derive unique project IDs for filter dropdown
  const uniqueProjects = useMemo(
    () => [...new Set(data.tasks.map((t) => t.project_id).filter(Boolean))],
    [data.tasks],
  );
  const visibleTasks = useMemo(() => {
    const query = search.trim().toLowerCase();
    return sortTasks(
      data.tasks
        .filter((task) => !statusFilter || task.status === statusFilter)
        .filter((task) => !projectFilter || task.project_id === projectFilter)
        .filter((task) => !query || task.id.toLowerCase().includes(query) || task.description.toLowerCase().includes(query)),
      sortKey,
    );
  }, [data.tasks, projectFilter, search, sortKey, statusFilter]);

  // ponytail: auto-expand and scroll to highlighted task after submit
  useEffect(() => {
    if (highlightTaskId) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- conditional highlight reset responds to highlightTaskId prop change; no cascading render
      setExpandedTaskId(highlightTaskId);
      setStatusFilter(null); // clear filter so the task is visible
      // Double rAF to wait for DOM render after state changes
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          highlightRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
      });
      onHighlightShown?.();
    }
  }, [highlightTaskId, onHighlightShown]);

  const toggleExpand = (taskId: string) => {
    if (onSelectTask) {
      onSelectTask(taskId);
    } else {
      setExpandedTaskId(expandedTaskId === taskId ? null : taskId);
    }
  };

  const handleInlineSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const desc = submitDesc.trim();
    if (!desc || (submitKind === "coding" && !submitProj.trim()) || !grpcSubmitTask) return;
    setSubmitting(true);
    try {
      const resp = await grpcSubmitTask(desc, submitProj.trim(), submitKind);
      if (resp.success) {
        showToast(resp.subtaskCount > 0 ? `Task ${shortId(resp.taskId)} — ${resp.subtaskCount} subtask${resp.subtaskCount > 1 ? "s" : ""}` : `Task ${shortId(resp.taskId)} submitted`, "success");
        onOptimisticAdd?.(resp.taskId, desc, submitProj.trim(), resp.subtaskCount,
          resp.subtasks?.map((s) => ({
            id: s.id,
            description: s.description,
            status: s.status,
            depends_on: [...(s.dependsOn ?? [])],
            assigned_worker: s.assignedWorker ?? undefined,
          }))
        );
        setSubmitDesc("");
        setSubmitProj("");
        onTaskCreated?.(resp.taskId);
      } else {
        showToast(`Submit failed: ${resp.error || resp.status}`, "error");
      }
    } catch (err) {
      showToast(`Submit failed: ${String(err)}`, "error");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Card stale={stale}>
      <CardHeader>
        <CardTitle>Tasks</CardTitle>
        <div className="flex items-center gap-2">
          <Badge>{data.total}</Badge>
          {data.pending_task_count > 0 && onFlush && (
            <button
              onClick={onFlush}
              aria-label="Flush pending tasks"
              className="btn-action-info px-2 py-0.5 rounded text-xs cursor-pointer"
            >
              Flush
            </button>
          )}
        </div>
      </CardHeader>

      {/* Inline task submit form — always visible when gRPC connected */}
      {grpcSubmitTask && (
        <form onSubmit={handleInlineSubmit} className="flex flex-wrap gap-2 mb-3">
          <select
            value={submitKind}
            onChange={(e) => setSubmitKind(e.target.value)}
            aria-label="Agent kind"
            className="bg-[var(--bg-primary)] border border-[var(--border-color)] rounded-md px-2 py-2 text-xs text-[var(--text-primary)] focus:border-blue-500 focus:outline-none"
          >
            {AGENT_MODES.map((mode) => (
              <option key={mode.kind} value={mode.kind}>{mode.label}</option>
            ))}
          </select>
          <input
            value={submitDesc}
            onChange={(e) => setSubmitDesc(e.target.value)}
            placeholder="New task..."
            aria-label="Task description"
            className="flex-1 bg-[var(--bg-primary)] border border-[var(--border-color)] rounded-md px-3 py-2 text-sm text-[var(--text-primary)] focus:border-blue-500 focus:outline-none"
          />
          <input
            value={submitProj}
            onChange={(e) => setSubmitProj(e.target.value)}
            placeholder={submitKind === "coding" ? "Project" : "Project (optional)"}
            aria-label="Project ID"
            required={submitKind === "coding"}
            className="w-28 bg-[var(--bg-primary)] border border-[var(--border-color)] rounded-md px-3 py-2 text-sm text-[var(--text-primary)] focus:border-blue-500 focus:outline-none"
          />
          <button
            type="submit"
            disabled={submitting || !submitDesc.trim() || (submitKind === "coding" && !submitProj.trim())}
            className="btn-action-info px-3 py-2 rounded-md text-xs font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed whitespace-nowrap"
          >
            {submitting ? "..." : "Submit"}
          </button>
        </form>
      )}

      {!data.available ? (
        <p className="text-sm text-[var(--text-muted)]"><Badge variant="unavailable">Unavailable</Badge></p>
      ) : (
        <>
          {Object.keys(data.status_counts).length > 0 && (
            <div className="flex flex-wrap gap-1.5 mb-2">
              {Object.entries(data.status_counts).map(([status, count]) => (
                <button
                  key={status}
                  onClick={() => setStatusFilter(statusFilter === status ? null : status)}
                  className={cn(
                    "text-xs px-1.5 py-0.5 rounded cursor-pointer",
                    statusBadgeClass(status),
                    statusFilter === status && "ring-1 ring-[var(--text-muted)]"
                  )}
                >
                  {status}: {count}
                </button>
              ))}
              {/* ponytail: project filter — client-side, derived from task list */}
              {uniqueProjects.length > 1 && (
                <select
                  value={projectFilter ?? ""}
                  onChange={(e) => setProjectFilter(e.target.value || null)}
                  aria-label="Filter by project"
                  className="text-xs bg-[var(--bg-primary)] border border-[var(--border-color)] text-[var(--text-primary)] rounded px-1.5 py-0.5"
                >
                  <option value="">All projects</option>
                  {uniqueProjects.map((p) => (
                    <option key={p} value={p}>{shortId(p)}</option>
                  ))}
                </select>
              )}
              {/* Sort buttons */}
              <select
                value={sortKey}
                onChange={(e) => setSortKey(e.target.value as SortKey)}
                aria-label="Sort tasks"
                className="text-xs bg-[var(--bg-primary)] border border-[var(--border-color)] text-[var(--text-primary)] rounded px-1.5 py-0.5"
              >
                <option value="time">Newest</option>
                <option value="status">Status</option>
                <option value="duration">Duration</option>
              </select>
            </div>
          )}

          {data.pending_task_count > 0 && (
            <p className="text-xs text-yellow-500 mb-2">
              {data.pending_task_count} pending task{data.pending_task_count !== 1 ? "s" : ""}
            </p>
          )}

          <input
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="搜索历史任务描述或 ID"
            aria-label="Search task history"
            className="w-full mb-2 bg-[var(--bg-primary)] border border-[var(--border-color)] rounded px-2 py-1 text-xs text-[var(--text-primary)]"
          />

          <ul className="space-y-1.5 max-h-[600px] overflow-y-auto" aria-label="Task list">
            {visibleTasks.map((task) => {
              const isSelected = (onSelectTask ? selectedTaskId : expandedTaskId) === task.id;
              const progressChip = taskListProgressChip(task);
              return (
              <li key={task.id} ref={task.id === highlightTaskId ? highlightRef : undefined}>
                <div
                  role="button"
                  tabIndex={0}
                  aria-expanded={isSelected}
                  aria-label={`${task.description}, status ${task.status}`}
                  data-testid="terminal-task-row"
                  className={cn(
                    "terminal-task-row border-l-2 pl-2 py-1 cursor-pointer hover:bg-[var(--bg-surface-alt)]/50 rounded-r transition-all duration-200",
                    statusBorderClass(task.status),
                    task.id === highlightTaskId && "highlight-ring",
                    isSelected && "is-selected",
                  )}
                  onClick={() => toggleExpand(task.id)}
                  onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggleExpand(task.id); } }}
                >
                  <div className="flex items-center justify-between text-sm">
                    <span className="text-[var(--text-primary)]">
                      {truncate(task.description, 40)}
                    </span>
                    <div className="flex items-center gap-1.5">
                      {progressChip && (
                        <span
                          className="terminal-task-progress-chip"
                          data-testid="terminal-task-progress-chip"
                          title={progressChip.phase || undefined}
                        >
                          {progressChip.percent}%
                          {progressChip.phase ? ` · ${truncate(progressChip.phase, 18)}` : ""}
                        </span>
                      )}
                      {task.status === "in_progress" && onPauseTask && (
                        <button
                          onClick={(e) => { e.stopPropagation(); onPauseTask(task.id); }}
                          aria-label={`Pause task ${shortId(task.id)}`}
                          className="btn-action-warn px-2 py-0.5 rounded text-xs cursor-pointer"
                        >
                          Pause
                        </button>
                      )}
                      {task.status === "paused" && onResumeTask && (
                        <button
                          onClick={(e) => { e.stopPropagation(); onResumeTask(task.id); }}
                          aria-label={`Resume task ${shortId(task.id)}`}
                          className="btn-action-ok px-2 py-0.5 rounded text-xs cursor-pointer"
                        >
                          Resume
                        </button>
                      )}
                      {(task.status === "in_progress" || task.status === "paused") && onCancelTask && (
                        <button
                          onClick={(e) => { e.stopPropagation(); onCancelTask(task.id); }}
                          aria-label={`Cancel task ${shortId(task.id)}`}
                          className="btn-action-error px-2 py-0.5 rounded text-xs cursor-pointer"
                        >
                          Cancel
                        </button>
                      )}
                      <span
                        className={cn("text-xs px-1.5 py-0.5 rounded", statusBadgeClass(task.status))}
                      >
                        {task.status}
                      </span>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 text-xs text-[var(--text-muted)] mt-0.5">
                    <span className="font-mono">{shortId(task.id)}</span>
                    {task.project_id && <span>proj: {shortId(task.project_id)}</span>}
                    <span className="text-cyan-400/70">{formatTaskDuration(task.created_at, task.updated_at)}</span>
                  </div>
                </div>

                {showInlineDetail && isSelected && (
                  <TaskDetail
                    task={task}
                    interactionLog={interactionLog[task.id] ?? []}
                    onNavigateFile={onNavigateFile}
                  />
                )}
              </li>
              );
            })}
          </ul>
        </>
      )}
    </Card>
  );
}
