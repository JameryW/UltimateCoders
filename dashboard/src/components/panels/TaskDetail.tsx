import { useState, useEffect, useRef, useMemo } from "react";
import DOMPurify from "dompurify";
import type { TaskSummary, SubtaskSummary, TaskEvent } from "@/types/dashboard";
import { InteractionLog } from "@/components/panels/InteractionLog";
import { ContextManifestTrail } from "@/components/panels/ContextManifestPanel";
import { DecisionRecordTrail } from "@/components/panels/DecisionRecordPanel";
import { KnowledgeOverviewPanel } from "@/components/panels/KnowledgeOverviewPanel";
import { WiringStatusPanel } from "@/components/panels/WiringStatusPanel";
import type { FileBrowserNavigateEvent } from "@/components/panels/FileBrowser";
import { renderMermaid } from "@/lib/mermaid";
import { AgentStepper, agentEventsFromTaskEvents } from "@/lib/agentStepper";
import { clampPercent, isSubtaskDone, isSubtaskRunning, subtaskShortLabel } from "@/lib/taskProgress";
import { cn, shortId, truncate, statusBadgeClass } from "@/lib/utils";

interface TaskDetailProps {
  task: TaskSummary;
  interactionLog: TaskEvent[];
  onNavigateFile?: (nav: FileBrowserNavigateEvent) => void;
  repoId?: string;
  /** Command-center: swarm subtask rows + session InteractionLog; no emoji timeline. */
  variant?: "default" | "terminal";
}

function MiniBar({ value }: { value: number }) {
  return (
    <span className="terminal-mini-bar blue" aria-hidden="true">
      <i style={{ width: `${clampPercent(value)}%` }} />
    </span>
  );
}

function OutputFiles({ events, onNavigateFile, repoId }: { events: TaskEvent[]; onNavigateFile?: (nav: FileBrowserNavigateEvent) => void; repoId?: string }) {
  const files: { path: string; type: string; subtask: string }[] = [];
  for (const ev of events) {
    if (ev.type === "subtask_completed" && ev.data.modified_files) {
      const mf = ev.data.modified_files as Array<{ path: string; type: string }>;
      for (const f of mf) {
        files.push({ path: f.path, type: f.type, subtask: ev.subtask_id ?? "" });
      }
    }
  }
  if (files.length === 0) return null;

  return (
    <div className="mb-2">
      <p className="text-xs text-[var(--text-secondary)] mb-1">
        Output Files: <span className="text-[var(--text-muted)]">{files.length} changed</span>
      </p>
      <div className="space-y-0.5">
        {files.map((f, idx) => {
          const icon = f.type === "created" ? "+" : f.type === "deleted" ? "−" : "~";
          const color = f.type === "created" ? "text-green-500" : f.type === "deleted" ? "text-red-500" : "text-yellow-500";
          const bg = f.type === "created" ? "file-created" : f.type === "deleted" ? "file-deleted" : "file-modified";
          return (
            <button
              key={`${f.subtask}:${f.type}:${f.path}:${idx}`}
              onClick={() => onNavigateFile?.({ repoId: repoId ?? "default", path: f.path })}
              className={cn("flex items-center gap-1.5 py-0.5 px-2 rounded text-xs w-full text-left hover:opacity-80", bg)}
            >
              <span className={cn("font-mono font-bold w-3 text-center", color)}>{icon}</span>
              <span className="font-mono text-[var(--text-primary)] truncate flex-1" title={f.path}>{f.path}</span>
              <span className={cn("text-[10px] px-1 rounded", color)}>{f.type.toUpperCase()}</span>
            </button>
          );
        })}
      </div>
    </div>
  );
}

function SubtaskDAG({ subtasks }: { subtasks: SubtaskSummary[] }) {
  const [svg, setSvg] = useState<string | null>(null);
  const [renderFailed, setRenderFailed] = useState(false);
  const idCounter = useRef(0);

  useEffect(() => {
    const hasDeps = subtasks.some((st) => st.depends_on.length > 0);
    if (!hasDeps || subtasks.length === 0) {
      // eslint-disable-next-line react-hooks/set-state-in-effect -- conditional reset when no deps; no cascading render (states become null/false)
      setSvg(null);
      setRenderFailed(false);
      return;
    }

    let cancelled = false;
    const idMap: Record<string, string> = {};
    subtasks.forEach((st, i) => {
      idMap[st.id] = `s${i + 1}`;
    });

    let graphDef = "graph LR\n";
    // Status-aware class definitions
    graphDef += "  classDef completed fill:#22c55e,stroke:#16a34a,color:#fff\n";
    graphDef += "  classDef failed fill:#ef4444,stroke:#dc2626,color:#fff\n";
    graphDef += "  classDef in_progress fill:#3b82f6,stroke:#2563eb,color:#fff\n";
    graphDef += "  classDef pending fill:#6b7280,stroke:#4b5563,color:#fff\n";

    for (const st of subtasks) {
      const nodeId = idMap[st.id]!;
      const label = truncate(st.description, 25)
        .replace(/[\r\n]+/g, " ")
        .replace(/"/g, "'")
        .replace(/[<>{}`[\]]/g, " ")
        .trim();
      graphDef += `  ${nodeId}["${label}"]\n`;
      // Apply status class
      const cls = st.status === "completed" ? "completed"
        : st.status === "failed" ? "failed"
        : st.status === "in_progress" ? "in_progress"
        : "pending";
      graphDef += `  class ${nodeId} ${cls}\n`;
      for (const depId of st.depends_on) {
        const depNode = idMap[depId];
        if (depNode) graphDef += `  ${depNode} --> ${nodeId}\n`;
      }
    }

    idCounter.current += 1;
    const mermaidId = `mermaid-dag-${idCounter.current}-${Date.now()}`;

    renderMermaid(mermaidId, graphDef).then((result) => {
      if (cancelled) return;
      if (result) {
        setSvg(DOMPurify.sanitize(result));
        setRenderFailed(false);
      } else {
        setSvg(null);
        setRenderFailed(true);
      }
    }).catch(() => {
      if (cancelled) return;
      setSvg(null);
      setRenderFailed(true);
    });

    return () => {
      cancelled = true;
    };
  }, [subtasks]);

  if (!svg && !renderFailed) return null;

  if (renderFailed && !svg) {
    return (
      <div className="mb-2">
        <p className="text-xs text-[var(--text-secondary)] mb-1">Subtask DAG:</p>
        <p className="text-xs text-[var(--text-muted)] italic">No dependency graph available</p>
      </div>
    );
  }

  return (
    <div className="mb-2">
      <p className="text-xs text-[var(--text-secondary)] mb-1">Subtask DAG:</p>
      <div dangerouslySetInnerHTML={{ __html: svg! }} role="img" aria-label="Subtask dependency graph" />
    </div>
  );
}


function SubtaskProgressBar({ subtasks }: { subtasks: SubtaskSummary[] }) {
  if (subtasks.length === 0) return null;
  const completed = subtasks.filter((s) => s.status === "completed").length;
  const failed = subtasks.filter((s) => s.status === "failed").length;
  const total = subtasks.length;
  const pct = Math.round((completed / total) * 100);
  return (
    <div className="mb-2">
      <div className="flex items-center justify-between mb-0.5">
        <span className="text-xs text-[var(--text-secondary)]">Progress</span>
        <span className="text-xs text-[var(--text-muted)]">{completed}/{total} ({pct}%)</span>
      </div>
      <div className="h-1.5 bg-[var(--bg-surface-alt)] rounded-full overflow-hidden flex">
        {completed > 0 && <div className="bg-green-500 h-full" style={{ width: (completed / total) * 100 + "%" }} />}
        {failed > 0 && <div className="bg-red-500 h-full" style={{ width: (failed / total) * 100 + "%" }} />}
      </div>
      {failed > 0 && <span className="text-[10px] text-red-500">{failed} failed</span>}
    </div>
  );
}

/** Inline real-time progress for an in-progress subtask.
 *  Renders phase label + percent bar + agent badge when phase/percent/step_agent
 *  are present (absent for pending/completed subtasks). */
function SubtaskProgress({ st }: { st: SubtaskSummary }) {
  if (st.phase == null && st.percent == null && st.step_agent == null) return null;
  const pct = st.percent != null ? Math.max(0, Math.min(100, Math.round(st.percent))) : null;
  return (
    <div className="mt-0.5 ml-2 flex items-center gap-2">
      {st.step_agent && (
        <span
          className="text-[10px] bg-cyan-500/20 text-cyan-400 px-1.5 py-0.5 rounded font-mono"
          title={`Coding agent: ${st.step_agent}`}
        >
          {st.step_agent}
        </span>
      )}
      {st.step_status && ["retrying", "skipped", "failed"].includes(st.step_status) && (
        <span
          className={`text-[10px] px-1.5 py-0.5 rounded font-mono ${
            st.step_status === "retrying"
              ? "bg-yellow-500/20 text-yellow-400"
              : st.step_status === "skipped"
                ? "bg-gray-500/20 text-gray-400"
                : "bg-red-500/20 text-red-400"
          }`}
          title={`Step status: ${st.step_status}`}
        >
          {st.step_status}
        </span>
      )}
      {st.parallel_group && st.parallel_step_count != null && st.parallel_step_count > 1 && (
        <span
          className="text-[10px] bg-yellow-500/20 text-yellow-400 px-1.5 py-0.5 rounded font-mono"
          title={`Parallel group: ${st.parallel_group} (${st.parallel_step_count} concurrent steps)`}
        >
          ↻{st.parallel_step_count} parallel
        </span>
      )}
      {st.phase && (
        <span className="text-[10px] text-blue-400 font-medium truncate" title={st.phase}>
          {st.phase}
        </span>
      )}
      {pct != null && (
        <div className="flex items-center gap-1 shrink-0">
          <div className="w-20 h-1 bg-[var(--bg-surface-alt)] rounded-full overflow-hidden">
            <div className="bg-blue-500 h-full rounded-full" style={{ width: `${pct}%` }} />
          </div>
          <span className="text-[10px] text-[var(--text-muted)] tabular-nums">{pct}%</span>
        </div>
      )}
      {st.step_total != null && st.step_index != null && (
        // worker.py sends 0-based step_index (enumerate); display 1-based to
        // match the phase label "step N/total: agent" and the type comment.
        <span className="text-[10px] text-[var(--text-muted)]" title={`Workflow step ${st.step_index + 1}/${st.step_total}`}>
          [{st.step_index + 1}/{st.step_total}]
        </span>
      )}
    </div>
  );
}

function EventTimeline({ events }: { events: TaskEvent[] }) {
  const [showAll, setShowAll] = useState(false);
  if (events.length === 0) return null;
  const EVENT_PREVIEW_COUNT = 50;
  const recent = showAll ? [...events].reverse() : events.slice(-EVENT_PREVIEW_COUNT).reverse();
  const typeIcon: Record<string, string> = {
    task_submitted: "📤", subtask_started: "▶️", subtask_assigned: "👤",
    subtask_completed: "✅", subtask_failed: "❌", tool_call: "🔧",
    tool_result: "📋", task_completed: "🏁", subtask_progress: "⏳",
  };
  return (
    <div className="mb-2">
      <p className="text-xs text-[var(--text-secondary)] mb-1">Timeline:</p>
      <div className="space-y-0.5 max-h-48 overflow-y-auto">
        {recent.map((ev, i) => (
          <div key={`${ev.timestamp}-${ev.type}-${i}`} className="flex items-center gap-1.5 text-xs">
            <span>{typeIcon[ev.type] ?? "•"}</span>
            <span className="text-[var(--text-muted)] w-16 shrink-0">{ev.timestamp ? new Date(ev.timestamp).toLocaleTimeString() : ""}</span>
            <span className="text-[var(--text-primary)] truncate">{ev.type}</span>
            {ev.subtask_id && <span className="text-[var(--text-muted)] font-mono">{shortId(ev.subtask_id)}</span>}
          </div>
        ))}
      </div>
      {!showAll && events.length > EVENT_PREVIEW_COUNT && (
        <button onClick={() => setShowAll(true)} className="text-[10px] text-blue-500 hover:underline mt-1">
          Show all {events.length} events
        </button>
      )}
    </div>
  );
}

function AgentShadowPanel({ events }: { events: TaskEvent[] }) {
  const stepper = useMemo(() => {
    const guard = new AgentStepper(512, 512, 32);
    for (const event of agentEventsFromTaskEvents(events.slice(-512))) {
      try {
        guard.ingest(event);
      } catch {
        break;
      }
    }
    return guard;
  }, [events]);
  if (stepper.commits.length === 0) return null;
  const recent = stepper.commits.slice(-5).reverse();
  return (
    <div className="mb-2">
      <p className="text-xs text-[var(--text-secondary)] mb-1">
        Agent shadow commits: <span className="text-[var(--text-muted)]">{stepper.commits.length} · {stepper.state}</span>
      </p>
      <div className="space-y-0.5 max-h-36 overflow-y-auto">
        {recent.map((commit) => (
          <div key={commit.id} className="flex items-center gap-1.5 text-xs">
            <span className="text-[var(--text-muted)] font-mono shrink-0">{commit.id}</span>
            <span className="text-[var(--text-primary)] truncate">{commit.summary}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

function SwarmSubtaskRow({ st }: { st: SubtaskSummary }) {
  const done = isSubtaskDone(st);
  const running = isSubtaskRunning(st);
  const pct = clampPercent(st.percent ?? (done ? 100 : 0));
  const marker = done ? "✓ done" : running ? "◐ running" : "◇ idle";
  return (
    <div
      className={cn("terminal-swarm-row", done && "is-done", running && "is-running")}
      data-testid="terminal-swarm-row"
      data-subtask-id={st.id}
    >
      <div className="terminal-swarm-row-topline">
        <strong title={st.id}>{subtaskShortLabel(st.id)}</strong>
        <span className={cn("terminal-swarm-marker", done ? "done" : running ? "running" : "idle")}>
          {marker}
        </span>
        <b className="terminal-swarm-pct">{pct}%</b>
      </div>
      <MiniBar value={pct} />
      <div className="terminal-swarm-row-meta">
        <span className="terminal-swarm-desc">{truncate(st.description, 48)}</span>
        {st.phase && <span className="terminal-swarm-phase">{st.phase}</span>}
        {st.step_agent && <span className="terminal-swarm-agent">{st.step_agent}</span>}
        {st.assigned_worker && (
          <span className="terminal-swarm-worker" title={st.assigned_worker}>
            {shortId(st.assigned_worker)}
          </span>
        )}
        <span className={cn("text-xs px-1 py-0 rounded", statusBadgeClass(st.status))}>{st.status}</span>
      </div>
    </div>
  );
}

export function TaskDetail({ task, interactionLog, onNavigateFile, repoId, variant = "default" }: TaskDetailProps) {
  const terminal = variant === "terminal";
  const subtasks = useMemo(() => task.subtasks ?? [], [task.subtasks]);
  const failedSubtasks = useMemo(() => subtasks.filter((s) => s.status === "failed"), [subtasks]);
  const [filterSubtaskId, setFilterSubtaskId] = useState("");
  const [expandedResults, setExpandedResults] = useState<Record<string, boolean>>({});

  return (
    <div
      className={cn(
        "pl-5 py-2 text-xs text-[var(--text-secondary)] space-y-3",
        terminal && "terminal-task-detail",
      )}
      role="region"
      aria-label={`Task detail: ${task.description}`}
    >
      {/* Task ID with copy button */}
      <div className="flex items-center gap-2">
        <span className="font-mono text-[var(--text-muted)]">{shortId(task.id)}</span>
        <button
          onClick={() => { void navigator.clipboard?.writeText(task.id).catch(() => {}); }}
          className="text-[var(--text-muted)] hover:text-[var(--text-primary)] transition-colors cursor-pointer"
          aria-label="Copy task ID"
          title="Copy full task ID"
        >
          <svg className="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012-2h8a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z" />
          </svg>
        </button>
      </div>
      {/* Progress bar — terminal mode uses history-head live strip instead */}
      {!terminal && <SubtaskProgressBar subtasks={subtasks} />}

      {/* Historical and live execution output */}
      <div>
        <div className="flex items-center justify-between mb-1">
          <span className="text-[var(--text-primary)] font-medium">Interaction Log ({interactionLog.length})</span>
          {subtasks.length > 1 && (
            <select
              value={filterSubtaskId}
              onChange={(e) => setFilterSubtaskId(e.target.value)}
              aria-label="Filter by subtask"
              className="text-xs bg-[var(--bg-primary)] border border-[var(--border-color)] text-[var(--text-primary)] rounded px-2 py-1"
            >
              <option value="">All subtasks</option>
              {subtasks.map((st) => (
                <option key={st.id} value={st.id}>
                  {truncate(st.description, 25)} ({subtaskShortLabel(st.id)})
                </option>
              ))}
            </select>
          )}
        </div>
        <InteractionLog
          events={interactionLog}
          filterSubtaskId={filterSubtaskId || undefined}
          variant={terminal ? "terminal" : "default"}
        />
      </div>

      {/* Event timeline — emoji path folded into session log in terminal/CC mode */}
      {!terminal && <EventTimeline events={interactionLog} />}
      <AgentShadowPanel events={interactionLog} />

      {/* Subtask list */}
      {subtasks.length > 0 && (
        <div>
          <div className="flex items-center gap-2 mb-1">
            <p className="text-[var(--text-primary)] font-medium">
              {terminal ? "swarm · subtasks" : "Subtasks:"}
            </p>
            {failedSubtasks.length > 0 && (
              <span className="text-[10px] bg-red-500/20 text-red-400 px-1.5 py-0.5 rounded font-medium">
                {failedSubtasks.length} failed
              </span>
            )}
          </div>
          {/* Failed subtask error summaries */}
          {failedSubtasks.length > 0 && (
            <div className="mb-2 space-y-0.5">
              {failedSubtasks.map((st) => (
                <div key={st.id} className="flex items-start gap-1.5 text-xs border-l-2 border-l-red-500/50 pl-2 py-0.5">
                  <span className="text-red-400 shrink-0">✗</span>
                  <span className="text-[var(--text-primary)] truncate">{truncate(st.description, 40)}</span>
                  {st.error && (
                    <span className="text-red-400/70 truncate" title={st.error}>{truncate(st.error, 50)}</span>
                  )}
                </div>
              ))}
            </div>
          )}
          {terminal ? (
            <div className="terminal-swarm-list" data-testid="terminal-swarm-list">
              {subtasks.map((st) => (
                <SwarmSubtaskRow key={st.id} st={st} />
              ))}
            </div>
          ) : (
            <div className="space-y-0.5">
              {subtasks.map((st) => (
                <div key={st.id}>
                  <div className="flex items-center justify-between gap-1">
                    <span className="truncate max-w-[200px]">
                      {truncate(st.description, 50)}
                      {st.depends_on.length > 0 && (
                        <span className="text-[var(--text-muted)] ml-2">
                          deps: {st.depends_on.map((d) => shortId(d)).join(", ")}
                        </span>
                      )}
                    </span>
                    <div className="flex items-center gap-1 shrink-0">
                      {st.assigned_worker && (
                        <span className="text-[10px] bg-cyan-500/20 text-cyan-400 px-1.5 py-0.5 rounded font-mono" title={`Worker: ${st.assigned_worker}`}>
                          {shortId(st.assigned_worker)}
                        </span>
                      )}
                      <span className={cn("text-xs px-1.5 py-0.5 rounded", statusBadgeClass(st.status))}>
                        {st.status}
                      </span>
                    </div>
                  </div>
                  <SubtaskProgress st={st} />
                  {st.result && (
                    <div className="mt-0.5 ml-2">
                      {st.result.length > 120 && !expandedResults[st.id] ? (
                        <p
                          className="text-[10px] text-[var(--text-muted)] truncate cursor-pointer hover:text-[var(--text-secondary)]"
                          title="Click to expand"
                          onClick={() => setExpandedResults((prev) => ({ ...prev, [st.id]: true }))}
                        >
                          ↳ {truncate(st.result, 120)} <span className="text-cyan-500">[+]</span>
                        </p>
                      ) : st.result.length > 120 && expandedResults[st.id] ? (
                        <div>
                          <pre
                            className="text-[10px] text-[var(--text-muted)] whitespace-pre-wrap break-words max-h-48 overflow-y-auto cursor-pointer hover:text-[var(--text-secondary)] bg-[var(--bg-primary)] border border-[var(--border-color)] rounded p-1.5 mt-0.5"
                            onClick={() => setExpandedResults((prev) => ({ ...prev, [st.id]: false }))}
                            title="Click to collapse"
                          >
                            {st.result}
                          </pre>
                          <span className="text-[10px] text-cyan-500 cursor-pointer" onClick={() => setExpandedResults((prev) => ({ ...prev, [st.id]: false }))}>[-] collapse</span>
                        </div>
                      ) : (
                        <p className="text-[10px] text-[var(--text-muted)] truncate" title={st.result}>
                          ↳ {truncate(st.result, 120)}
                        </p>
                      )}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
          {terminal && subtasks.some((st) => st.result) && (
            <div className="mt-2 space-y-0.5">
              {subtasks.filter((st) => st.result).map((st) => (
                <p key={`result-${st.id}`} className="text-[10px] text-[var(--text-muted)] truncate" title={st.result}>
                  ↳ {subtaskShortLabel(st.id)} · {truncate(st.result ?? "", 100)}
                </p>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Output files */}
      <OutputFiles events={interactionLog} onNavigateFile={onNavigateFile} repoId={repoId} />

      {/* Mermaid DAG */}
      <SubtaskDAG subtasks={subtasks} />

      {/* Context compilation trail — what this task's prompts were built from */}
      <ContextManifestTrail taskId={task.id} />

      {/* Decision record trail — verdict, route and local effects per attempt */}
      <DecisionRecordTrail taskId={task.id} />

      {/* Knowledge overview — evidence/claim counts and gate denials per task */}
      <KnowledgeOverviewPanel taskId={task.id} />

      {/* Execution wirings — which opt-in upgrades are armed in this deployment */}
      <WiringStatusPanel />
    </div>
  );
}
