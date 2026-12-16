/**
 * UC Orchestrator Extension — Task orchestration for UltimateCoders.
 *
 * Registers:
 * - /uc submit <description>     — Submit a task for orchestration
 * - /uc status [task-id]         — Check task status (styled)
 * - /uc cancel <task-id> [<st>]  — Cancel task or specific subtask
 * - /uc pause <task-id>          — Pause task after current wave
 * - /uc resume <task-id>         — Resume a paused task
 * - /uc search <query>           — Search across indexed repos
 * - /uc help                     — Show help
 *
 * Keyboard shortcuts:
 * - Ctrl+T        — Open SubtaskTree overlay
 * - Ctrl+Shift+T  — Open TaskList overlay
 * - Ctrl+Shift+F  — Open SubtaskTree on first failed subtask
 *
 * LLM-callable tools:
 * - uc_memory  — Read/write/search/delete UC layered memory
 * - uc_search  — Search UC hybrid index (text + semantic + AST)
 * - uc_task    — Task lifecycle: submit/cancel/pause/resume/status
 * - uc_index   — Index management: index_repo/list_repos/get_state/remove_index
 * - uc_file    — File operations: list_dir/get_file
 * - uc_worker  — Worker status: list workers, check capacity/heartbeat
 * - uc_deepseek_web_search / uc_deepseek_web_fetch — DeepSeek Search/Fetch
 *   (registered only when DEEPSEEK_API_KEY is set; HTTP via UC Python)
 *
 * UI features:
 * - Rich progress widget above editor (real-time subtask progress)
 * - SubtaskTree overlay (Ctrl+T) with keyboard navigation
 * - TaskList overlay (Ctrl+Shift+T)
 * - Jump to first failed subtask (Ctrl+Shift+F)
 * - Custom message renderer for task results
 * - Connection status in footer
 */

import type { ExtensionAPI, ExtensionCommandContext, ExtensionContext } from "@oh-my-pi/pi-coding-agent";
import type { KeyId } from "@oh-my-pi/pi-tui";
import { UCOrchestrator, type TaskState } from "./orchestrator/orchestrator";
import { GrpcBridge } from "./orchestrator/grpc-bridge";
import { registerMemoryTools } from "./orchestrator/memory-bridge";
import { registerTaskTools, isSpawnDisabled } from "./orchestrator/task-bridge";
import { registerIndexTools } from "./orchestrator/index-bridge";
import { registerFileTools } from "./orchestrator/file-bridge";
import { registerWorkerTools } from "./orchestrator/worker-bridge";
import { registerSchedulerTools } from "./orchestrator/scheduler-bridge";
import { registerDeepSeekWebTools } from "./orchestrator/deepseek-web-bridge";
import { createProgressWidget, type ProgressWidgetState, type SubtaskProgressInfo } from "./ui/progress-widget";
import { createSubtaskTreeOverlay } from "./ui/subtask-tree-overlay";
import { createTaskListOverlay } from "./ui/task-list-overlay";
import { createTaskResultRenderer } from "./ui/task-result-renderer";
import { FooterStatusRenderer, type StatusRenderer } from "./ui/status-renderer";
import { formatTaskList, formatTaskDetail, sortTasksForStatus, highlightQuery } from "./ui/status-formatter";
import type { OrchestratorEventType, OrchestratorEvents } from "./orchestrator/events";
import {
	formatHarnessPlan,
	NanoHarnessRouter,
	parseHarnessCommand,
} from "./harness/nano_harness_router";
import {
	MetaSkillAdapter,
	type ExecutorTier,
	metaSkillAdapterEnabled,
} from "./skills/meta_skill_adapter";
import {
	behaviorEventsFromToolCalls,
	behaviorProfile,
	formatBehaviorProfile,
} from "./telemetry/behavior_fingerprint";
import { readFileSync } from "node:fs";
import {
	formatHarvestReport,
	SessionFarmer,
	type WorkTurn,
} from "./harvest/session_farmer";
import {
	HarnessHandbook,
	RiseHarnessEvolver,
	formatEvolutionReport,
	type FlippingTask,
	type HarnessHandbookEntry,
	type HarnessResponsibility,
} from "./harness/rise_harness_evolver";
import {
	GovernedEvolverGate,
	formatGateDecision,
	type EvaluationCase,
	type GateOptions,
	type HarnessProposal,
} from "./harness/governed_evolver_gate";
import {
	TaskFamilyHarnessRouter,
	XRepoSkillDistiller,
	formatXRepoSkillReport,
	type HarnessProfile,
	type SkillOutcome,
	type SkillTrace,
	type TaskFamily,
} from "./skills/xreposkill_distiller";
import {
	ExLabelCurator,
	formatCurationReport,
	type ExperienceRecord,
	type TestCoverageInput,
} from "./rl/exlabel_curator";
import {
	StalenessAdaptiveTrustRegion,
	buildTitoBatch,
	formatT1Report,
	replayMoERoutes,
	t1DenseReward,
	type ClipRange,
	type SampledToken,
} from "./rl/t1_sat_async_rl";
import {
	RSTQuadrupleSynthesizer,
	formatSynthesisReport,
	type Quadruple,
	type SynthesizerOptions,
} from "./rl/rst_synthesizer";
import {
	DiDPOTrainer,
	formatDiDPOReport,
	type TrajectorySample,
} from "./rl/didpo_trainer";
import {
	SelfHarnessEvolver,
	formatSelfHarnessReport,
	type InteractionSample,
} from "./rl/agent_lightning";
import {
	combineTokenAdvantages,
	communicationTokenCredit,
	filterCommunicationFacts,
	formatTokenCreditReport,
	rubricAdvantage,
	type CommunicationFact,
	type RubricItem,
} from "./rl/token_credit_opsd";
import {
	NullModelGate,
	PnPProcessVerifier,
	ThreeValuedGate,
	formatProcessRewardReport,
	type PolicyPackage,
	type ProcessArtifact,
} from "./rl/pnp_process_verifier";
import {
	CensoredMemoryModel,
	CompilerTcb,
	InfraRsi,
	formatInfraRsiReport,
	type CompilerFingerprint,
	type MemoryTrial,
} from "./rl/infra_rsi";
import { S3Swarm, formatSwarmReport } from "./rl/s3_swarm_rl";
import {
	TriGrpoTree,
	formatTriGrpoReport,
	type TrajectoryNode,
} from "./rl/trigrpo_tree";
import {
	TriGrpoTreeCredit,
	formatTriGrpoSiblingReport,
	type CreditBranch,
} from "./rl/trigrpo_tree_credit";
import {
	SinkFlexMagpieTrainer,
	formatSinkFlexReport,
	memoryEstimate,
	type PtaResponse,
	type RolePreference,
} from "./rl/sinkflex_magpie_rl";
import {
	HarnessFlowMcts,
	formatHarnessFlowReport,
} from "./rl/harness_flow_mcts";

export default function ucOrchestratorExtension(pi: ExtensionAPI): void {
	pi.setLabel("UC Orchestrator");

	const bridge = new GrpcBridge();
	const orchestrator = new UCOrchestrator(pi, undefined, bridge);

	// ── Live state for widgets/overlays ─────────────────────────
	const progressState: Map<string, ProgressWidgetState> = new Map();
	let statusRenderer: StatusRenderer | undefined;
	// ponytail: F31 — the working message is one global slot; tasks run
	// concurrently (RPC fire-and-forget, restored tasks), so task_complete must
	// only clear the message if it still belongs to the completing task.
	let lastWorkingTaskId: string | null = null;

	// ── Restore persisted tasks on startup ──────────────────────
	orchestrator.restore().catch((err) => {
		pi.logger.warn(`Failed to restore tasks: ${err}`);
	});

	// ── Register message renderer for task results ──────────────
	// ponytail: F15 — the renderer resolves the live task snapshot via getter
	// (message details carry only taskId/status/subtaskCount), so expanding a
	// task-result message shows its subtask rows.
	pi.registerMessageRenderer("uc-task-result", createTaskResultRenderer((id) => orchestrator.getTaskState(id)));

	// ── Wire orchestrator events → UI updates ───────────────────
	pi.on("session_start", async (_event, ctx) => {
		// Clear stale handlers from a previous session that never got session_shutdown
		orchestrator.events.clear();

		statusRenderer = new FooterStatusRenderer(ctx.ui);
		statusRenderer.setField("conn", "UC: ready");

		const progressEvents: OrchestratorEventType[] = [
			"task_planning", "task_decomposed", "task_complete",
			"task_resumed", "task_cancelled",
			"subtask_start", "subtask_end", "subtask_failed",
			"subtask_progress",
			"connection_state",
			"reconnect_progress",
		];

		for (const type of progressEvents) {
			orchestrator.events.on(type, (data) => {
				handleOrchestratorEvent(type, data, ctx as unknown as ExtensionCommandContext);
			});
		}
	});

	pi.on("session_shutdown", async () => {
		await orchestrator.destroy();
		progressState.clear();
	});

	// ── Event handler ───────────────────────────────────────────

	// ponytail: F27 — per-reason failure messages for /uc status|cancel|pause|
	// resume. The old toasts were hardcoded ("task not found") whatever the
	// cause, so a typo'd subtask id blamed the task and an ambiguous prefix
	// gave no way forward. `candidates` are the matches or recent task ids.
	// ponytail: recent task ids (newest-first, ≤5) for usage hints — mirrors the
	// candidates the resolver already surfaces on a not_found/ambiguous failure,
	// so a /uc cancel|pause|resume with NO id names what's available instead of a
	// bare "Usage:" the user can't act on without a separate /uc status.
	function recentTaskIds(): string[] {
		return orchestrator.getAllTaskStates()
			.slice()
			.sort((a, b) => b.createdAt - a.createdAt)
			.slice(0, 5)
			.map((t) => t.id);
	}
	function controlFailureMessage(
		verb: string,
		tid: string,
		r: Extract<import("./orchestrator/orchestrator").ControlOutcome, { ok: false }>,
		currentStatus?: string,
	): string {
		const list = (r.candidates ?? []).join(", ") || "(none)";
		switch (r.reason) {
			case "not_found":
				return `${verb} failed: no task matches "${tid}". Recent tasks: ${list}`;
			case "ambiguous":
				return `${verb} failed: "${tid}" matches multiple tasks: ${list}`;
			case "subtask_not_found":
				return `${verb} failed: no such subtask in task. Subtasks: ${list}`;
			case "bad_state":
				// ponytail: name the current state so the user knows WHY the verb was
				// rejected (was "not in a cancel-able state" — no hint whether the task
				// was completed/paused/failed). currentStatus is re-resolved at the call
				// site; absent only when resolveTask itself failed (then bad_state wouldn't
				// fire — task exists for bad_state), so the fallback stays generic.
				return currentStatus
					? `${verb} failed: task "${tid}" is ${currentStatus}, not ${verb.toLowerCase()}-able`
					: `${verb} failed: task "${tid}" is not in a ${verb.toLowerCase()}-able state`;
			case "rpc_failed":
				// T6 #642 C3 — authority flip: the Rust RPC is the mutation; when it
				// fails nothing changed locally (and nothing will until it succeeds).
				return `${verb} failed: the Rust gateway did not confirm the request — local state left unchanged`;
		}
	}

	// ponytail: re-resolve the task's CURRENT status for the bad_state failure
	// message — cancelTask/pauseTask/resumeTask reject on state, so the task
	// exists; resolveTask(idOrPrefix) returns it (or a ControlOutcome if the
	// prefix itself was ambiguous/not_found, in which case bad_state wouldn't
	// have fired). controlState superseded by status when it differs (paused
	// keeps status=in_progress, so prefer the badge the user sees: controlState).
	function currentStatusFor(tid: string): string | undefined {
		const r = orchestrator.resolveTask(tid);
		if ("status" in r) return r.controlState && r.controlState !== "running" ? `${r.status} [${r.controlState}]` : r.status;
		return undefined;
	}

	function handleOrchestratorEvent(
		type: OrchestratorEventType,
		data: OrchestratorEvents[OrchestratorEventType],
		ctx: ExtensionCommandContext,
	): void {
		switch (type) {
			case "task_planning": {
				const d = data as OrchestratorEvents["task_planning"];
				progressState.set(d.taskId, { task: getTaskOrEmpty(d.taskId) });
				lastWorkingTaskId = d.taskId;
				ctx.ui.setWorkingMessage(`UC: Planning ${d.taskId.slice(0, 8)}...`);
				// ponytail: F32 — attribute the footer field so concurrent tasks
				// don't read as one anonymous "UC: planning".
				statusRenderer?.setField("active", `UC: ${d.taskId.slice(0, 8)} · planning`);
				break;
			}
			case "task_decomposed": {
				const d = data as OrchestratorEvents["task_decomposed"];
				lastWorkingTaskId = d.taskId;
				// T6 #642 C4 — no waveCount: execution ordering is the Rust
				// gateway's job now (publish dispatch + claim loop).
				ctx.ui.setWorkingMessage(`UC: ${d.subtaskCount} subtasks (server-dispatched)`);
				break;
			}
			case "subtask_start": {
				const d = data as OrchestratorEvents["subtask_start"];
				lastWorkingTaskId = d.taskId;
				ctx.ui.setWorkingMessage(`UC: ${d.description.slice(0, 40)}`);
				// ponytail: refresh the widget's task snapshot so the now-running
				// subtask shows in the "running" list immediately. Without this, ps.task
				// stayed stale from task_planning until subtask_end — the running row
				// was invisible for the subtask's whole lifetime if no progress event fired.
				const task = orchestrator.getTaskState(d.taskId);
				if (task) {
					// ponytail: F14 — create the state if missing. Entries were only
					// created by task_planning (new submits) and subtask_progress
					// (remote workers), so resumed tasks and local-execution subtasks
					// never got the rich widget at all.
					let ps = progressState.get(d.taskId);
					if (!ps) {
						ps = { task: getTaskOrEmpty(d.taskId) };
						progressState.set(d.taskId, ps);
					}
					ps.task = task;
					// ponytail: F19 — seed the progress entry at dispatch so elapsed
					// starts now (not at the first progress event — local subtasks
					// never emit those, so without this they'd get no elapsed at all).
					// percent -1 = no data yet; the widget skips negatives. Don't
					// clobber an existing entry (retries re-fire subtask_start).
					if (!ps.progressBySubtask) ps.progressBySubtask = new Map<string, SubtaskProgressInfo>();
					if (!ps.progressBySubtask.has(d.subtaskId)) {
						ps.progressBySubtask.set(d.subtaskId, { phase: "starting", percent: -1, firstSeen: Date.now() });
					}
					ctx.ui.setWidget(`uc-${d.taskId}`, createProgressWidget(() => ps!));
				}
				break;
			}
			case "subtask_end":
			case "subtask_failed": {
				const d = data as OrchestratorEvents["subtask_end"] | OrchestratorEvents["subtask_failed"];
				const task = orchestrator.getTaskState(d.taskId);
				if (task) {
					const ps = progressState.get(d.taskId);
					if (ps) {
						ps.task = task;
						// Clear progress entry for terminal subtasks (completed/failed)
						ps.progressBySubtask?.delete(d.subtaskId);
						ctx.ui.setWidget(`uc-${d.taskId}`, createProgressWidget(() => ps));
					}
				}
				break;
			}
			case "subtask_progress": {
				const d = data as OrchestratorEvents["subtask_progress"];
				let ps = progressState.get(d.taskId);
				if (!ps) {
					ps = { task: getTaskOrEmpty(d.taskId) };
					progressState.set(d.taskId, ps);
				}
				if (!ps.progressBySubtask) {
					ps.progressBySubtask = new Map<string, SubtaskProgressInfo>();
				}
				const info: SubtaskProgressInfo = {
					phase: d.phase,
					percent: d.percent,
				};
				if (d.stepIndex !== undefined) info.stepIndex = d.stepIndex;
				if (d.stepTotal !== undefined) info.stepTotal = d.stepTotal;
				if (d.stepAgent !== undefined) info.stepAgent = d.stepAgent;
				if (d.stepStatus !== undefined) info.stepStatus = d.stepStatus;
				if (d.stepSummary !== undefined) info.stepSummary = d.stepSummary;
				if (d.parallelGroup !== undefined) info.parallelGroup = d.parallelGroup;
				if (d.parallelStepCount !== undefined) info.parallelStepCount = d.parallelStepCount;
				// ponytail: F19 — carry firstSeen across the wholesale replace so
				// elapsed keeps counting from dispatch (seeded at subtask_start).
				info.firstSeen = ps.progressBySubtask.get(d.subtaskId)?.firstSeen ?? Date.now();
				ps.progressBySubtask.set(d.subtaskId, info);
				ctx.ui.setWidget(`uc-${d.taskId}`, createProgressWidget(() => ps!));
				break;
			}
			case "task_complete": {
				const d = data as OrchestratorEvents["task_complete"];
				ctx.ui.setWidget(`uc-${d.taskId}`, undefined);
				progressState.delete(d.taskId);
				// ponytail: F31 — only clear the working message if it still belongs
				// to this task; a concurrent task's "UC: Wave 2/3" must survive.
				if (lastWorkingTaskId === d.taskId) {
					ctx.ui.setWorkingMessage(undefined);
					lastWorkingTaskId = null;
				}
				// ponytail: F32 — attribute the terminal state, then hand the footer
				// slot to a still-active task if one exists (else clear it — the
				// field was never cleared before, so "UC: failed" showed all session).
				const stillActive = orchestrator.getAllTaskStates().filter(
					(t) => t.status === "in_progress" || t.status === "planning",
				);
				statusRenderer?.setField(
					"active",
					stillActive.length > 0
						? `UC: ${stillActive[0].id.slice(0, 8)} · ${stillActive[0].status}`
						: `UC: ${d.taskId.slice(0, 8)} · ${d.status}`,
				);
				break;
			}
			case "task_resumed":
			case "task_cancelled": {
				// ponytail: F32 — attribute; events all carry taskId. (task_paused
				// died with the wave machine — pause is gate-side now, C3.)
				const d = data as OrchestratorEvents["task_resumed"];
				statusRenderer?.setField("active", `UC: ${d.taskId.slice(0, 8)} · ${type.replace("task_", "")}`);
				break;
			}
			case "connection_state": {
				const d = data as OrchestratorEvents["connection_state"];
				statusRenderer?.setField("conn", d.connected ? "UC: connected" : "UC: disconnected");
				break;
			}
			case "reconnect_progress": {
				// ponytail: F10 — live reconnect countdown in the footer. Each backoff
				// wait fires this once; connection_state(true) overwrites it back to
				// "UC: connected" when the bridge recovers.
				const d = data as OrchestratorEvents["reconnect_progress"];
				const secs = Math.max(1, Math.ceil(d.nextRetryMs / 1000));
				statusRenderer?.setField("conn", `UC: reconnecting · try ${d.attempt} · ${secs}s`);
				break;
			}
		}
	}

	function getTaskOrEmpty(taskId: string): TaskState {
		return orchestrator.getTaskState(taskId) ?? {
			id: taskId, description: "", status: "planning", controlState: "running",
			subtasks: [], createdAt: Date.now(),
		};
	}

	// ── Keyboard shortcuts ──────────────────────────────────────

	// ponytail: shared subtask-tree opener — used by Ctrl+T, Ctrl+Shift+F
	// (cursorOnFailed), and the task-list detail `t` jump (cursorOnTaskId).
	// One builder so the onRetry/onJumpToTask wiring stays identical across all
	// three entry points; previously the tree was re-built inline twice.
	async function openSubtaskTree(
		ctx: ExtensionCommandContext,
		opts?: { cursorOnFailed?: boolean; cursorOnTaskId?: string },
	) {
		await ctx.ui.custom(
			createSubtaskTreeOverlay({
				tasks: () => orchestrator.getAllTaskStates(),
				cursorOnFailed: opts?.cursorOnFailed,
				cursorOnTaskId: opts?.cursorOnTaskId,
				onRetry: async (taskId, subtaskId) => {
					// Per-subtask retry: reset + re-dispatch ONLY the cursor's failed
					// subtask (+ its cascade-cancelled downstream), leaving other
					// failed subtasks untouched. Distinct from task-scoped resumeTask.
					const ok = await orchestrator.retrySubtask(taskId, subtaskId, ctx as unknown as ExtensionCommandContext);
					if (ok) {
						ctx.ui.notify(`Retrying subtask ${subtaskId.slice(0, 8)} — re-dispatched`, "info");
					} else {
						ctx.ui.notify(`Cannot retry ${subtaskId.slice(0, 8)}: not a failed subtask (or deps incomplete)`, "warning");
					}
				},
				onJumpToTask: (taskId) => {
					// `d` — close tree (done() is called by the overlay) then open the
					// task-list straight into that task's detail.
					void openTaskList(ctx as unknown as ExtensionCommandContext, taskId);
				},
				onClose: () => {},
			}),
			{ overlay: true },
		);
	}

	// ponytail: shared task-list opener — used by Ctrl+Shift+T (list) and the
	// subtask-tree `d` jump (lands in detail via initialDetailTaskId).
	async function openTaskList(ctx: ExtensionCommandContext, initialDetailTaskId?: string) {
		await ctx.ui.custom(
			createTaskListOverlay({
				tasks: () => orchestrator.getAllTaskStates(),
				getTask: (taskId) => orchestrator.getTaskState(taskId),
				onAction: async (taskId, action) => {
					// c/p/r quick actions — mirrors /uc cancel|pause|resume.
					const r = action === "cancel"
						? await orchestrator.cancelTask(taskId, undefined, ctx as unknown as ExtensionCommandContext)
						: action === "pause"
							? await orchestrator.pauseTask(taskId, ctx as unknown as ExtensionCommandContext)
							: await orchestrator.resumeTask(taskId, ctx as unknown as ExtensionCommandContext);
					// ponytail: return ok so the overlay can show in-overlay confirmation
					// (flashMsg) on success; surface failure via notify (warning toast).
					if (!r.ok) {
						ctx.ui.notify(`Cannot ${action} task ${taskId.slice(0, 8)}: ${r.reason === "bad_state" ? "wrong state" : r.reason}`, "warning");
					}
					return r.ok;
				},
				initialDetailTaskId,
				// ponytail: `t` in detail opens the subtask tree on this task — the
				// reverse of the tree's `d` → detail jump. Close the list first so
				// overlays don't stack (the overlay calls done() before onJumpToTree).
				onJumpToTree: (taskId) => {
					void openSubtaskTree(ctx as unknown as ExtensionCommandContext, { cursorOnTaskId: taskId });
				},
				onClose: () => {},
			}),
			{ overlay: true },
		);
	}

	pi.registerShortcut("ctrl+t" as KeyId, {
		description: "Open UC subtask tree",
		handler: async (ctx) => {
			await openSubtaskTree(ctx as unknown as ExtensionCommandContext);
		},
	});

	pi.registerShortcut("ctrl+shift+t" as KeyId, {
		description: "Open UC task list",
		handler: async (ctx) => {
			await openTaskList(ctx as unknown as ExtensionCommandContext);
		},
	});

	pi.registerShortcut("ctrl+shift+f" as KeyId, {
		description: "Jump to first failed subtask",
		handler: async (ctx) => {
			// ponytail: open the subtask tree with the cursor pre-set to the first
			// failed subtask — fastest path to the `R` retry key. No failed subtask →
			// but distinguish: a task-level failure with NO subtasks (decompose failed
			// before any ran) reads as "failed" to the user, so "No failed subtasks" alone
			// was confusing — the user saw a failed task and a toast denying any. Point
			// them at the task-level recovery path (/uc resume, or the list's `r`) instead.
			const hasFailedSub = orchestrator.getAllTaskStates().some((t) =>
				t.subtasks.some((s) => s.status === "failed"));
			if (!hasFailedSub) {
				const hasFailedTask = orchestrator.getAllTaskStates().some((t) => t.status === "failed");
				ctx.ui.notify(
					hasFailedTask
						? "No failed subtasks — use /uc resume <task-id> (or `r` in the task list) for a task-level failure"
						: "No failed subtasks",
					"info",
				);
				return;
			}
			await openSubtaskTree(ctx as unknown as ExtensionCommandContext, { cursorOnFailed: true });
		},
	});

	// ── /uc command ─────────────────────────────────────────────

	const SUBCOMMANDS = ["submit", "status", "cancel", "pause", "resume", "search", "schedule", "harness", "behavior", "harvest", "rise", "evolve", "xreposkill", "exlabel", "t1", "rst", "didpo", "lightning", "tokencredit", "pnp", "infrar", "swarm", "trigrpo", "trigrpo-sibling", "sinkflex", "harness-search", "help"];

	pi.registerCommand("uc", {
		description: "UltimateCoders task orchestration",
		getArgumentCompletions: (prefix: string) => {
			// ponytail: F33 — past the first word, complete TASK IDS for the
			// commands that take one (ids are long and only ever displayed
			// truncated — completion is the usability win next to F26 prefix
			// matching). cancel's 3rd word (subtask id) is left out: low freq.
			const words = prefix.split(/\s+/);
			if (words.length >= 2 && ["status", "cancel", "pause", "resume"].includes(words[0])) {
				const frag = words[words.length - 1];
				return orchestrator.getAllTaskStates()
					.filter((t) => t.id.startsWith(frag))
					.slice(0, 10)
					.map((t) => ({ label: `${t.id.slice(0, 14)} (${t.status})`, value: t.id }));
			}
			const first = words[0] ?? "";
			if (!prefix) return SUBCOMMANDS.map((s) => ({ label: s, value: s }));
			return SUBCOMMANDS
				.filter((s) => s.startsWith(first))
				.map((s) => ({ label: s, value: s }));
		},
		handler: async (args: string, ctx: ExtensionCommandContext) => {
			const parts = args.trim().split(/\s+/);
			const subcommand = parts[0] ?? "help";
			const rest = parts.slice(1).join(" ");

			switch (subcommand) {
				case "submit": {
					if (!rest) {
						ctx.ui.notify("Usage: /uc submit <task description>", "error");
						return;
					}
					if (isSpawnDisabled()) {
						// ponytail: F38 — English like every other user-facing string.
					ctx.ui.notify("Subtask spawning disabled (UC_NO_SPAWN). Use /uc status to view existing tasks.", "error");
						return;
					}
					// ponytail: immediate confirmation — submitTask returns the task id, but
					// the call site discarded it. The user saw only the async "Planning..."
					// footer, with no confirmation the command landed. Show the task id so the
					// user can /uc status <id> immediately. Mirrors #469's success-notify pattern.
					// ponytail: submitTask can THROW on decomposition failure ("Decomposer returned
					// no subtasks"), and the call site had no try/catch — the error was an uncaught
					// rejection with no user feedback. Mirror /uc search's try/catch: surface the
					// failure as an error toast. (submitTask persists the task before decomposing,
					// so a failed decompose leaves a planning task the user can still /uc status.)
					try {
						const submittedId = await orchestrator.submitTask(rest, ctx);
						ctx.ui.notify(`Submitted task ${submittedId.slice(0, 8)} — /uc status ${submittedId.slice(0, 8)} for detail`, "info");
					} catch (e) {
						ctx.ui.notify(`Submit failed: ${e}`, "error");
					}
					return;
				}
				case "status": {
					const taskId = rest.trim() || undefined;
					// ponytail: pass live terminal columns so /uc status (notify toast,
					// no overlay compositor truncation backstop) caps long desc/error
					// lines to the actual width instead of fixed 50/60/100.
					const cols = (ctx.ui as any)?.terminal?.columns;
					if (!taskId) {
						// ponytail: sort active/failed tasks first — getAllTaskStates returns
						// Map insertion order (oldest first), so a /uc status toast with many
						// completed tasks buried the live/failed tasks a user is watching at
						// the bottom of a fixed toast. Toast is fixed-height, so surfacing
						// the actionable tasks up top is the difference between seen and
						// scrolled-off. sortTasksForStatus is shared w/ the selfcheck.
						const tasks = sortTasksForStatus(orchestrator.getAllTaskStates());
						const lines = formatTaskList(tasks, ctx.ui.theme, cols);
						// ponytail: hint the detail path — the list shows truncated ids +
						// a status each, but a new user has no cue that /uc status <id>
						// expands one. Append only when there are tasks (empty list already
						// says "No tasks"); one dim line, cheap to skip on narrow terminals.
						if (tasks.length > 0) {
							lines.push(ctx.ui.theme.fg("dim", "/uc status <task-id> for detail"));
						}
						ctx.ui.notify(lines.join("\n"), "info");
					} else {
						// ponytail: F26 — prefix resolution; UI only shows truncated ids.
						// resolveTask returns a task or a failure outcome (never ok:true).
						const resolved = orchestrator.resolveTask(taskId);
						if ("ok" in resolved) {
							if (!resolved.ok) {
								ctx.ui.notify(controlFailureMessage("Status", taskId, resolved), "error");
							}
							return;
						}
						const lines = formatTaskDetail(resolved, ctx.ui.theme, cols, 10);
						ctx.ui.notify(lines.join("\n"), "info");
					}
					return;
				}
				case "cancel": {
					const cancelParts = rest.trim().split(/\s+/);
					const tid = cancelParts[0];
					const subtaskId = cancelParts[1];
					if (!tid) {
						const recent = recentTaskIds().join(", ") || "(none)";
						ctx.ui.notify(`Usage: /uc cancel <task-id> [<subtask-id>]\nRecent tasks: ${recent}`, "error");
						return;
					}
					const r = await orchestrator.cancelTask(tid, subtaskId, ctx);
					if (!r.ok) {
						ctx.ui.notify(controlFailureMessage("Cancel", tid, r, currentStatusFor(tid)), "error");
					} else {
						// ponytail: success feedback — without this, /uc cancel was silent on
						// success. The task_cancelled event fires later (async footer update),
						// but the user had no immediate confirmation the command landed.
						ctx.ui.notify(subtaskId
							? `Cancelled subtask ${subtaskId.slice(0, 8)} in task ${tid.slice(0, 8)}`
							: `Cancelled task ${tid.slice(0, 8)}`, "info");
					}
					return;
				}
				case "pause": {
					// ponytail: F29 — take the first token (cancel already did; pause/
					// resume took the whole remainder, so "/uc pause uc-1 why" failed).
					const tid = rest.trim().split(/\s+/)[0];
					if (!tid) {
						const recent = recentTaskIds().join(", ") || "(none)";
						ctx.ui.notify(`Usage: /uc pause <task-id>\nRecent tasks: ${recent}`, "error");
						return;
					}
					const r = await orchestrator.pauseTask(tid, ctx);
					if (!r.ok) {
						ctx.ui.notify(controlFailureMessage("Pause", tid, r, currentStatusFor(tid)), "error");
					} else {
						ctx.ui.notify(`Paused task ${tid.slice(0, 8)}`, "info");
					}
					return;
				}
				case "resume": {
					const tid = rest.trim().split(/\s+/)[0];
					if (!tid) {
						const recent = recentTaskIds().join(", ") || "(none)";
						ctx.ui.notify(`Usage: /uc resume <task-id>\nRecent tasks: ${recent}`, "error");
						return;
					}
					const r = await orchestrator.resumeTask(tid, ctx);
					if (!r.ok) {
						ctx.ui.notify(controlFailureMessage("Resume", tid, r, currentStatusFor(tid)), "error");
					} else {
						ctx.ui.notify(`Resumed task ${tid.slice(0, 8)}`, "info");
					}
					return;
				}
				case "search": {
					if (!rest) {
						ctx.ui.notify("Usage: /uc search <query>", "error");
						return;
					}
					try {
						const results = await bridge.searchCode(rest);
						if (!results || results.length === 0) {
							ctx.ui.notify("No results found.", "info");
							return;
						}
						// ponytail: notify() is a toast with no ANSI-aware truncation
						// backstop (unlike the overlay compositor), so cap each line's
						// plain content to the live terminal width. Path/snippet are plain
						// text — slice before building the line. Undefined cols (headless)
						// keeps the legacy fixed caps (80 path / 120 snippet).
						const cols = (ctx.ui as any)?.terminal?.columns as number | undefined;
						const SHOWN = 20;
						// ponytail: sort by score DESC before capping — the server usually returns
						// relevance-sorted, but a defensive client sort guarantees the top-20 slice
						// holds the highest-score results (a server that didn't sort would otherwise
						// bury the best matches past the cap). Missing/NaN/non-finite score sorts last
						// (0 fallback); NaN would otherwise make the comparator return NaN (unstable sort).
						const scoreOf = (r: any): number =>
							typeof r.score === "number" && Number.isFinite(r.score) ? r.score : 0;
						const sorted = results.slice().sort((a: any, b: any) => scoreOf(b) - scoreOf(a));
						const shown = sorted.slice(0, SHOWN);
						const lines = shown.map(
							(r: any) => {
								// ponytail: fall back to "?" when the field is empty (not just null/undefined) —
								// `??` leaves "" as-is, so an empty repoId/path rendered "[ ]" / bare " — ".
								const orQ = (v: unknown) => (typeof v === "string" && v.trim() ? v : "?");
								const repo = orQ(r.repoId ?? r.repo_id);
								const path = orQ(r.filePath ?? r.file_path);
								// ponytail: show the score when it's a real finite number (incl. 0) — a 0-score
								// result is the lowest-relevance hit, not an unscored one. The old truthy check
								// (`r.score ?`) hid 0-score results alongside unscored ones, so the lowest rank
								// looked indistinguishable from "no score". Use a numeric-type check that excludes
								// NaN (typeof NaN === "number", so it'd otherwise render "(NaN)").
								const score = typeof r.score === "number" && Number.isFinite(r.score) ? ` (${r.score.toFixed(2)})` : "";
								// ponytail: line range — SearchResultItem carries start_line/end_line but
								// the search output never showed them, so a match's location in the file
								// was invisible. `:L42` (single line) or `:L42-50` (range) after the score.
								// Fallback: endLine is optional for a single-line match (some sources omit
								// it), so show `:L{start}` when only start is present (was: dropped entirely).
								const startL = r.startLine ?? r.start_line;
								const endL = r.endLine ?? r.end_line;
								// ponytail: guard with Number.isFinite — typeof NaN === "number", so the old
								// check would render ":LNaN" / ":LNaN-NaN" (and NaN !== NaN made the range
								// branch fire). Finite numbers only; NaN/Infinity → no tag.
								const lineTag = Number.isFinite(startL)
									? (Number.isFinite(endL) && endL !== startL
										? ` :L${startL}-${endL}`
										: ` :L${startL}`)
									: "";
								// ponytail: match-type tag — shows how the match was found (text/semantic/
								// ast/hybrid). A hybrid search producing a text match vs a semantic match
								// reads differently; the tag answers "why did this rank here?". Short
								// single-letter labels to keep the line short. Only when matchType present.
								const mt = r.matchType ?? r.match_type ?? "";
								const mtTag = mt ? ` ${mt.charAt(0).toUpperCase()}${mt.slice(1)}` : "";
								const snippet = (r.snippet ?? "").replace(/\s+/g, " ").trim();
								// `  [repo] path score\n      snippet` — the path line prefix
								// is `  [repo] ` (~6 + repo) + score + lineTag + mtTag; cap path so it fits.
								const pathPrefix = `  [${repo}] `;
								// ponytail: account for the score tag's length — use the tag's actual length
								// (score is "" when unscored), not a truthy check on r.score (which would
								// under-budget the path when score is 0, the case #525 fixed for display).
								const pathBudget = cols !== undefined
									? Math.max(0, cols - pathPrefix.length - score.length - lineTag.length - mtTag.length)
									: 80;
								// ponytail: slice the PLAIN path, then highlight the query match — a search for a
								// filename or symbol whose name is in the path (e.g. "auth" → src/auth.ts) showed
								// the path raw, so the match in the path was as invisible as the snippet was pre-#519.
								const plainPath = path.length > pathBudget
									? path.slice(0, Math.max(0, pathBudget - 1)) + "…"
									: path;
								const pathStr = highlightQuery(plainPath, rest, (c, t) => ctx.ui.theme.fg(c, t));
								// snippet line prefix is 6 spaces; cap the snippet body.
								const snipBudget = cols !== undefined ? Math.max(0, cols - 6) : 120;
								// ponytail: highlight the query match IN the snippet — the result just dumped the
								// raw snippet, so the user had to eyeball-scan to find where the query landed. Slice
								// the PLAIN snippet first (never a themed string — ANSI splits on slice), THEN wrap
								// query occurrences via highlightQuery (shared w/ the selfcheck). Warning-colored span.
								const plainSnip = snippet.length > snipBudget
									? snippet.slice(0, Math.max(0, snipBudget - 1)) + "…"
									: snippet;
								const highlightedSnip = highlightQuery(plainSnip, rest, (c, t) => ctx.ui.theme.fg(c, t));
								const snip = snippet ? `\n      ${highlightedSnip}` : "";
								// ponytail: AST symbol metadata — SearchResultItem carries symbol_name +
								// symbol_kind (only present on Ast/Hybrid matches). Shows "fn myFunc" or
								// "class Foo" before the snippet, so the user knows WHICH symbol matched
								// without reading the snippet. Only when symbolName is present.
								const symName = r.symbolName ?? r.symbol_name;
								const symKind = r.symbolKind ?? r.symbol_kind;
								// ponytail: highlight the query in the symbol NAME (not the kind — that's a type
								// keyword, not the query). A search for a symbol by name showed ⟦fn myFunc⟧ raw;
								// the match in the name was as invisible as the snippet was pre-#519.
								const symNameHi = symName ? highlightQuery(symName, rest, (c, t) => ctx.ui.theme.fg(c, t)) : "";
								const symTag = (symNameHi && symKind) ? `\n      ⟦${symKind} ${symNameHi}⟧` : (symNameHi ? `\n      ⟦${symNameHi}⟧` : "");
								return `${pathPrefix}${pathStr}${score}${lineTag}${mtTag}${symTag}${snip}`;
							},
						);
						// ponytail: if we truncated the result set, say so — "Found 50"
						// while only listing 20 misled users into thinking the rest were
						// lost or that 20 was the total.
						const header = results.length > SHOWN
							? `Found ${results.length} result(s) — showing first ${SHOWN}:`
							: `Found ${results.length} result(s):`;
						ctx.ui.notify([header, ...lines].join("\n"), "info");
					} catch (e) {
						ctx.ui.notify(`Search failed: ${e}`, "error");
					}
					return;
				}
				case "schedule": {
					// ponytail: /uc schedule — scheduler status / actions.
					// Sub-actions: trigger <id>, add <desc> <cron> [flags], remove <id>,
					// pause <id>, resume <id>.
					// No args → show scheduler status (toast, mirrors /uc status).
					const subParts = rest.trim().split(/\s+/).filter(Boolean);
					const subAction = subParts[0] ?? "";
					try {
						if (subAction === "trigger") {
							const jobId = subParts[1];
							if (!jobId) {
								ctx.ui.notify("Usage: /uc schedule trigger <job-id>", "error");
								return;
							}
							const r = await bridge.triggerSchedulerJob(jobId);
							if (!r.success) {
								ctx.ui.notify(`Trigger failed: ${r.error ?? "unknown error"}`, "error");
							} else {
								ctx.ui.notify(`Triggered job ${r.jobId.slice(0, 14)}`, "info");
							}
							return;
						}
						if (subAction === "remove") {
							const jobId = subParts[1];
							if (!jobId) {
								ctx.ui.notify("Usage: /uc schedule remove <job-id>", "error");
								return;
							}
							const r = await bridge.removeJob(jobId);
							if (!r.ok) {
								ctx.ui.notify(`Remove failed: ${r.error}`, "error");
							} else {
								ctx.ui.notify(`Removed job ${jobId.slice(0, 14)}`, "info");
							}
							return;
						}
						if (subAction === "pause" || subAction === "resume") {
							const jobId = subParts[1];
							if (!jobId) {
								ctx.ui.notify(`Usage: /uc schedule ${subAction} <job-id>`, "error");
								return;
							}
							const enabled = subAction === "resume";
							const r = await bridge.setSchedulerJobEnabled(jobId, enabled);
							if (!r.ok) {
								ctx.ui.notify(
									`${subAction === "pause" ? "Pause" : "Resume"} failed: ${r.error}`,
									"error",
								);
							} else if (r.enabled) {
								ctx.ui.notify(`Resumed job ${jobId.slice(0, 14)} — firing again`, "info");
							} else {
								ctx.ui.notify(
									`Paused job ${jobId.slice(0, 14)} — kept with its history, will not fire until resumed`,
									"info",
								);
							}
							return;
						}
						if (subAction === "add") {
							// /uc schedule add <description> <cron> [--project <id>] [--night-start HH:MM --night-end HH:MM] [--tz <zone>]
							const args = subParts.slice(1);
							if (args.length < 2) {
								ctx.ui.notify(
									"Usage: /uc schedule add <description> <cron> [--project <id>] [--night-start HH:MM --night-end HH:MM] [--tz <zone>]",
									"error",
								);
								return;
							}
							const description = args[0];
							const cron = args[1];
							let projectId = "";
							let nightStart: string | undefined;
							let nightEnd: string | undefined;
							let timezone: string | undefined;
							for (let i = 2; i < args.length; i++) {
								if (args[i] === "--project" && args[i + 1]) { projectId = args[++i]; }
								else if (args[i] === "--night-start" && args[i + 1]) { nightStart = args[++i]; }
								else if (args[i] === "--night-end" && args[i + 1]) { nightEnd = args[++i]; }
								else if (args[i] === "--tz" && args[i + 1]) { timezone = args[++i]; }
							}
							const r = await bridge.addCronJob({
								description,
								cronExpression: cron,
								projectId,
								nightWindowStart: nightStart,
								nightWindowEnd: nightEnd,
								timezone,
							});
							if (!r.ok) {
								ctx.ui.notify(`Add cron job failed: ${r.error}`, "error");
							} else {
								ctx.ui.notify(`Added cron job ${r.jobId.slice(0, 14)} (${cron})`, "info");
							}
							return;
						}
						// No sub-action (or unknown) → show scheduler status
						const status = await bridge.getSchedulerStatus();
						if (!status.available) {
							ctx.ui.notify("(scheduler service unavailable — gRPC server may be down)", "info");
							return;
						}
						const lines: string[] = [];
						lines.push(`Scheduler: ${status.isRunning ? "running" : "stopped"}`);
						if (status.nightWindow) {
							const nw = status.nightWindow;
							lines.push(`Night window: ${nw.start}-${nw.end} (${nw.enabled ? "enabled" : "disabled"})`);
						}
						if (status.jobs.length === 0) {
							lines.push("Jobs: (none)");
						} else {
							lines.push("Jobs:");
							for (const j of status.jobs) {
								const en = j.enabled ? "on" : "paused";
								const last = j.lastRun ? ` last=${j.lastRun}` : "";
								const next = j.nextRun ? ` next=${j.nextRun}` : "";
								lines.push(`  [${en}] ${j.id.slice(0, 14)}: ${j.name} (${j.cron})${last}${next}`);
							}
						}
						if (status.executionHistory.length > 0) {
							lines.push("Recent executions:");
							for (const h of status.executionHistory.slice(0, 10)) {
								const tag = h.status ?? (h.success ? "ok" : "fail");
								const err = h.error ? ` — ${h.error}` : "";
								lines.push(`  [${tag}] ${h.jobName} @ ${h.executedAt}${err}`);
							}
						}
						lines.push(ctx.ui.theme.fg("dim", "/uc schedule trigger|add|remove|pause|resume <args> for actions"));
						ctx.ui.notify(lines.join("\n"), "info");
					} catch (e) {
						ctx.ui.notify(`Schedule failed: ${e}`, "error");
					}
					return;
				}
				case "harness": {
					const parsed = parseHarnessCommand(rest.split(/\s+/).filter(Boolean));
					if (!parsed) {
						ctx.ui.notify(
							"Usage: /uc harness <small|mid|strong> <repo-generation|bug-fix|localized-edit|test-generation>",
							"error",
						);
						return;
					}
					const plan = new NanoHarnessRouter().route(parsed.tier, parsed.task);
					ctx.ui.notify(formatHarnessPlan(plan), "info");
					return;
				}
				case "behavior": {
					const tid = rest.trim() || lastWorkingTaskId;
					if (!tid) {
						ctx.ui.notify("Usage: /uc behavior <task-id>", "error");
						return;
					}
					const resolved = orchestrator.resolveTask(tid);
					if ("ok" in resolved) {
						ctx.ui.notify(controlFailureMessage("Behavior", tid, resolved), "error");
						return;
					}
					const events = behaviorEventsFromToolCalls(
						resolved.subtasks.flatMap((subtask) => subtask.recentToolCalls ?? []),
					);
					if (events.length === 0) {
						ctx.ui.notify(
							`Task ${resolved.id.slice(0, 8)} has no observed search/edit/test tool calls yet`,
							"info",
						);
						return;
					}
					ctx.ui.notify(formatBehaviorProfile(behaviorProfile(events)), "info");
					return;
				}
				case "harvest": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc harvest <turns.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as unknown;
						const rawTurns = Array.isArray(parsed)
							? parsed
							: (parsed as { turns?: unknown } | null)?.turns;
						if (!Array.isArray(rawTurns)) {
							throw new Error("expected an array of turns or { turns: [...] }");
						}
						const farmer = new SessionFarmer();
						for (const raw of rawTurns) {
							if (!raw || typeof raw !== "object") {
								throw new Error("each turn must be an object");
							}
							const turn = raw as Record<string, unknown>;
							const record: WorkTurn = {
								id: String(turn.id ?? ""),
								sessionId: String(turn.sessionId ?? ""),
								turn: Number(turn.turn ?? 0),
								request: String(turn.request ?? ""),
								files: Array.isArray(turn.files) ? turn.files.map(String) : [],
								commit: typeof turn.commit === "string" ? turn.commit : undefined,
								tests: Array.isArray(turn.tests) ? turn.tests.map(String) : undefined,
							};
							farmer.record(record);
						}
						const report = farmer.harvest();
						ctx.ui.notify(formatHarvestReport(report), "info");
					} catch (err) {
						ctx.ui.notify(
							`Harvest failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "rise": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc rise <diagnostics.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							handbook?: unknown;
							tasks?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.tasks)) {
							throw new Error("expected an object with a tasks array");
						}
						const handbook = new HarnessHandbook();
						const rawHandbook = Array.isArray(parsed.handbook) ? parsed.handbook : [];
						const validResponsibilities = new Set([
							"command_execution",
							"feedback_truncation",
							"context_compression",
							"completion_gate",
						]);
						for (const raw of rawHandbook) {
							const entry = raw as Partial<HarnessHandbookEntry> | null;
							if (
								!entry ||
								typeof entry.responsibility !== "string" ||
								!validResponsibilities.has(entry.responsibility) ||
								typeof entry.sourceFile !== "string" ||
								typeof entry.functionName !== "string"
							) {
								throw new Error("handbook entry is malformed");
							}
							handbook.register({
								responsibility: entry.responsibility as HarnessResponsibility,
								sourceFile: entry.sourceFile,
								functionName: entry.functionName,
								notes: typeof entry.notes === "string" ? entry.notes : "",
							});
						}
						const report = new RiseHarnessEvolver(handbook).diagnose(
							parsed.tasks as FlippingTask[],
						);
						ctx.ui.notify(formatEvolutionReport(report), "info");
					} catch (err) {
						ctx.ui.notify(
							`RiseHarness failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "evolve": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc evolve <proposal.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							parentSnapshot?: unknown;
							options?: unknown;
							proposal?: unknown;
							regressionCases?: unknown;
							newTaskCases?: unknown;
						};
						if (
							typeof parsed.parentSnapshot !== "string" ||
							!parsed.proposal ||
							typeof parsed.proposal !== "object" ||
							!Array.isArray(parsed.regressionCases) ||
							!Array.isArray(parsed.newTaskCases)
						) {
							throw new Error(
								"expected parentSnapshot, proposal, regressionCases and newTaskCases",
							);
						}
						const gate = new GovernedEvolverGate(
							parsed.parentSnapshot,
							(parsed.options ?? {}) as GateOptions,
						);
						const candidate = parsed.proposal as HarnessProposal;
						const evaluation = gate.evaluate(
							candidate,
							parsed.regressionCases as EvaluationCase[],
							parsed.newTaskCases as EvaluationCase[],
						);
						ctx.ui.notify(
							formatGateDecision(gate.promote(candidate, evaluation)),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`Governed evolution failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "xreposkill": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc xreposkill <traces.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							family?: unknown;
							profiles?: unknown;
							traces?: unknown;
							outcomes?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.traces)) {
							throw new Error("expected an object with a traces array");
						}
						const router = new TaskFamilyHarnessRouter();
						if (Array.isArray(parsed.profiles)) {
							for (const raw of parsed.profiles) {
								router.register(raw as HarnessProfile);
							}
						}
						const profile =
							typeof parsed.family === "string"
								? router.resolve(parsed.family as TaskFamily)
								: undefined;
						const distiller = new XRepoSkillDistiller();
						for (const raw of parsed.traces) {
							distiller.record(raw as SkillTrace);
						}
						const candidates = distiller.candidates();
						const outcomes = Array.isArray(parsed.outcomes)
							? (parsed.outcomes as SkillOutcome[])
							: [];
						const evaluations = outcomes.length
							? distiller.evaluate(candidates, outcomes)
							: [];
						ctx.ui.notify(
							formatXRepoSkillReport(candidates, evaluations, profile),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`XRepoSkill failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "exlabel": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc exlabel <candidates.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							records?: unknown;
							candidates?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.candidates)) {
							throw new Error("expected an object with a candidates array");
						}
						const curator = new ExLabelCurator();
						if (Array.isArray(parsed.records)) {
							for (const raw of parsed.records) {
								curator.learn(raw as ExperienceRecord);
							}
						}
						const candidates = parsed.candidates as Array<{
							task: string;
							tests: TestCoverageInput;
						}>;
						ctx.ui.notify(
							formatCurationReport(curator.curateBatch(candidates)),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`ExLabel failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "t1": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc t1 <tokens.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							tokens?: unknown;
							mask?: unknown;
							logRatios?: unknown;
							verifier?: { passed?: unknown; total?: unknown };
						};
						if (!parsed || !Array.isArray(parsed.tokens)) {
							throw new Error("expected an object with a tokens array");
						}
						const batch = buildTitoBatch(
							parsed.tokens as SampledToken[],
							Array.isArray(parsed.mask) ? parsed.mask.map(Boolean) : [],
						);
						const routes = replayMoERoutes(parsed.tokens as SampledToken[]);
						let clip: ClipRange | undefined;
						if (Array.isArray(parsed.logRatios) && parsed.logRatios.length > 0) {
							clip = new StalenessAdaptiveTrustRegion().clipRange(
								parsed.logRatios.map(Number),
							);
						}
						let reward: number | undefined;
						if (parsed.verifier && typeof parsed.verifier === "object") {
							reward = t1DenseReward({
								passed: Number(parsed.verifier.passed ?? 0),
								total: Number(parsed.verifier.total ?? 0),
							});
						}
						ctx.ui.notify(formatT1Report(batch, routes, clip, reward), "info");
					} catch (err) {
						ctx.ui.notify(
							`T1 failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "rst": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc rst <seed.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							seed?: unknown;
							options?: unknown;
							rounds?: unknown;
						};
						if (!parsed || !parsed.seed || typeof parsed.seed !== "object") {
							throw new Error("expected a seed object");
						}
						const synthesizer = new RSTQuadrupleSynthesizer(
							parsed.seed as Quadruple,
							(parsed.options ?? {}) as SynthesizerOptions,
						);
						const report =
							typeof parsed.rounds === "number"
								? synthesizer.generate(parsed.rounds)
								: synthesizer.generate();
						ctx.ui.notify(formatSynthesisReport(report), "info");
					} catch (err) {
						ctx.ui.notify(
							`RST failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "didpo": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc didpo <samples.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							samples?: unknown;
							encode?: {
								sampleId?: unknown;
								discovered?: unknown;
								committed?: unknown;
								groupBaseline?: unknown;
							};
						};
						if (!parsed || !Array.isArray(parsed.samples) || parsed.samples.length === 0) {
							throw new Error("expected a non-empty samples array");
						}
						const samples = parsed.samples as TrajectorySample[];
						const trainer = new DiDPOTrainer();
						const anchors = trainer.fit(samples);
						const options = parsed.encode ?? {};
						const sample =
							(typeof options.sampleId === "string"
								? samples.find((candidate) => candidate.id === options.sampleId)
								: undefined) ?? samples[0]!;
						const credit = trainer.encode(
							sample,
							options.discovered !== false,
							options.committed !== false,
							typeof options.groupBaseline === "number" ? options.groupBaseline : 0,
						);
						ctx.ui.notify(formatDiDPOReport(credit, anchors.length), "info");
					} catch (err) {
						ctx.ui.notify(
							`DiDPO failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "lightning": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc lightning <samples.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							samples?: unknown;
							regressionScores?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.samples)) {
							throw new Error("expected an object with a samples array");
						}
						const rawScores =
							parsed.regressionScores && typeof parsed.regressionScores === "object"
								? (parsed.regressionScores as Record<string, { baseline: number; candidate: number }>)
								: {};
						const regressionScores = new Map(
							Object.entries(rawScores).map(([id, score]) => [
								id,
								{ baseline: Number(score.baseline), candidate: Number(score.candidate) },
							]),
						);
						const report = new SelfHarnessEvolver().evolve(
							parsed.samples as InteractionSample[],
							regressionScores,
						);
						ctx.ui.notify(formatSelfHarnessReport(report), "info");
					} catch (err) {
						ctx.ui.notify(
							`Self-Harness failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "tokencredit": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc tokencredit <facts.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							facts?: unknown;
							totalTokens?: unknown;
							rubrics?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.facts)) {
							throw new Error("expected an object with a facts array");
						}
						const filtered = filterCommunicationFacts(
							parsed.facts as CommunicationFact[],
						);
						const totalTokens = Number(parsed.totalTokens ?? 0);
						const credit = communicationTokenCredit(filtered, totalTokens);
						let final = credit;
						let activeRubricItems = 0;
						if (Array.isArray(parsed.rubrics) && parsed.rubrics.length > 0) {
							const rubric = rubricAdvantage(parsed.rubrics as RubricItem[]);
							activeRubricItems = rubric.activeItems;
							final = combineTokenAdvantages({
								outcomeAdvantage: 0,
								tokenCredit: credit,
								rubricAdvantage: rubric.advantage,
							});
						}
						ctx.ui.notify(
							formatTokenCreditReport(filtered, credit, final, activeRubricItems),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`TokenCredit failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "pnp": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc pnp <artifacts.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							artifacts?: unknown;
							policy?: unknown;
							context?: unknown;
							nullModel?: {
								baseline?: unknown;
								candidate?: unknown;
								minDelta?: unknown;
							};
						};
						if (!parsed || !Array.isArray(parsed.artifacts)) {
							throw new Error("expected an object with an artifacts array");
						}
						const reward = new PnPProcessVerifier().aggregate(
							parsed.artifacts as ProcessArtifact[],
						);
						const gate =
							parsed.policy && typeof parsed.policy === "object"
								? new ThreeValuedGate().evaluate(
										parsed.policy as PolicyPackage,
										(parsed.context ?? {}) as Record<string, string | undefined>,
									)
								: undefined;
						const nullModel =
							parsed.nullModel && typeof parsed.nullModel === "object"
								? new NullModelGate(
										typeof parsed.nullModel.minDelta === "number"
											? parsed.nullModel.minDelta
											: undefined,
									).evaluate(
										Number(parsed.nullModel.baseline),
										Number(parsed.nullModel.candidate),
									)
								: undefined;
						ctx.ui.notify(
							formatProcessRewardReport(reward, gate, nullModel),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`PnP verifier failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "infrar": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc infrar <input.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							memoryTrials?: unknown;
							oomLimitGb?: unknown;
							compiler?: {
								version?: unknown;
								patch?: unknown;
								fingerprints?: unknown;
							};
							rsi?: {
								baselineMfu?: unknown;
								trialGains?: unknown;
								targetMfu?: unknown;
							};
						};
						if (!parsed || typeof parsed !== "object") {
							throw new Error("expected an object");
						}
						const memory =
							Array.isArray(parsed.memoryTrials) && parsed.memoryTrials.length > 0
								? new CensoredMemoryModel(
										typeof parsed.oomLimitGb === "number" ? parsed.oomLimitGb : undefined,
									).fit(parsed.memoryTrials as MemoryTrial[])
								: undefined;
						let tcb: ReturnType<CompilerTcb["check"]> | undefined;
						if (parsed.compiler && typeof parsed.compiler === "object") {
							const fingerprints = Array.isArray(parsed.compiler.fingerprints)
								? (parsed.compiler.fingerprints as CompilerFingerprint[])
								: undefined;
							tcb = new CompilerTcb(fingerprints).check(
								String(parsed.compiler.version ?? ""),
								String(parsed.compiler.patch ?? ""),
							);
						}
						let optimization: ReturnType<InfraRsi["optimize"]> | undefined;
						if (parsed.rsi && typeof parsed.rsi === "object") {
							if (!Array.isArray(parsed.rsi.trialGains)) {
								throw new Error("rsi.trialGains must be an array");
							}
							optimization = new InfraRsi(
								typeof parsed.rsi.targetMfu === "number" ? parsed.rsi.targetMfu : undefined,
							).optimize(
								Number(parsed.rsi.baselineMfu),
								parsed.rsi.trialGains.map(Number),
							);
						}
						if (!memory && !tcb && !optimization) {
							throw new Error("nothing to evaluate: supply memoryTrials, compiler, or rsi");
						}
						ctx.ui.notify(formatInfraRsiReport(memory, tcb, optimization), "info");
					} catch (err) {
						ctx.ui.notify(
							`Infra RSI failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "swarm": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc swarm <swarm.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							agents?: unknown;
							rounds?: unknown;
							discoveries?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.agents)) {
							throw new Error("expected an object with an agents array");
						}
						const agents = parsed.agents.map(String);
						const swarm = new S3Swarm(agents);
						const rounds = Array.isArray(parsed.rounds) ? parsed.rounds : [];
						for (const raw of rounds) {
							const discoveries =
								raw && typeof raw === "object"
									? ((raw as { discoveries?: unknown }).discoveries as
											| Record<string, string[]>
											| undefined)
									: undefined;
							if (!discoveries || typeof discoveries !== "object") {
								throw new Error("each round requires a discoveries object");
							}
							swarm.runRound(discoveries);
						}
						let metrics = swarm.metrics();
						if (rounds.length === 0) {
							const discoveries =
								parsed.discoveries && typeof parsed.discoveries === "object"
									? (parsed.discoveries as Record<string, string[]>)
									: {};
							metrics = swarm.runRound(discoveries);
						}
						ctx.ui.notify(
							formatSwarmReport(metrics, agents.length, Math.max(1, rounds.length)),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`Swarm failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "trigrpo": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc trigrpo <nodes.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							nodes?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.nodes)) {
							throw new Error("expected an object with a nodes array");
						}
						const tree = new TriGrpoTree();
						for (const raw of parsed.nodes) {
							if (!raw || typeof raw !== "object") {
								throw new Error("each node must be an object");
							}
							const node = raw as Partial<TrajectoryNode>;
							tree.add({
								id: String(node.id ?? ""),
								promptId: String(node.promptId ?? ""),
								taskFamily: String(node.taskFamily ?? ""),
								parentId:
									node.parentId === null || node.parentId === undefined
										? null
										: String(node.parentId),
								reward: Number(node.reward),
							});
						}
						ctx.ui.notify(
							formatTriGrpoReport(tree.advantages(), tree.best()),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`TriGRPO failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "trigrpo-sibling": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc trigrpo-sibling <branches.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							branches?: unknown;
							siblings?: unknown;
							creditId?: unknown;
							mask?: unknown;
						};
						if (!parsed || !Array.isArray(parsed.branches)) {
							throw new Error("expected an object with a branches array");
						}
						const tree = new TriGrpoTreeCredit();
						for (const raw of parsed.branches) {
							tree.add(raw as CreditBranch);
						}
						if (Array.isArray(parsed.siblings)) {
							for (const raw of parsed.siblings) {
								if (!raw || typeof raw !== "object") {
									throw new Error("each sibling must be an object");
								}
								const sibling = raw as {
									sourceId?: unknown;
									siblingId?: unknown;
									reward?: unknown;
									tokenCount?: unknown;
								};
								tree.addSuccessfulSibling(
									String(sibling.sourceId ?? ""),
									String(sibling.siblingId ?? ""),
									Number(sibling.reward),
									typeof sibling.tokenCount === "number"
										? sibling.tokenCount
										: undefined,
								);
							}
						}
						const tokenCredit =
							typeof parsed.creditId === "string"
								? {
										id: parsed.creditId,
										values: tree.tokenCredit(
											parsed.creditId,
											Array.isArray(parsed.mask)
												? parsed.mask.map(Boolean)
												: undefined,
										),
									}
								: undefined;
						ctx.ui.notify(
							formatTriGrpoSiblingReport(
								tree.advantages(),
								tree.best(),
								tokenCredit,
							),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`TriGRPO sibling failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "sinkflex": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc sinkflex <input.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							attention?: { ell?: unknown; stdOutput?: unknown; sinkEta?: unknown };
							memory?: { baselineGb?: unknown; optimizedGb?: unknown };
							preferences?: unknown;
							responses?: unknown;
							priorAbility?: unknown;
						};
						if (!parsed || typeof parsed !== "object") {
							throw new Error("expected an object");
						}
						const trainer = new SinkFlexMagpieTrainer();
						const attention =
							parsed.attention && typeof parsed.attention === "object"
								? trainer.attention(
										Number(parsed.attention.ell),
										Number(parsed.attention.stdOutput),
										typeof parsed.attention.sinkEta === "number"
											? { sinkEta: parsed.attention.sinkEta }
											: {},
									)
								: undefined;
						const memory =
							parsed.memory && typeof parsed.memory === "object"
								? memoryEstimate(
										Number(parsed.memory.baselineGb),
										Number(parsed.memory.optimizedGb),
									)
								: undefined;
						const aggregate = Array.isArray(parsed.preferences)
							? trainer.aggregate(parsed.preferences as RolePreference[])
							: undefined;
						const estimate = Array.isArray(parsed.responses)
							? trainer.estimate(
									parsed.responses as PtaResponse[],
									typeof parsed.priorAbility === "number"
										? parsed.priorAbility
										: undefined,
								)
							: undefined;
						if (!attention && !memory && !aggregate && !estimate) {
							throw new Error(
								"nothing to evaluate: supply attention, memory, preferences, or responses",
							);
						}
						ctx.ui.notify(
							formatSinkFlexReport(attention, memory, aggregate, estimate),
							"info",
						);
					} catch (err) {
						ctx.ui.notify(
							`SINKFLEX failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
				case "harness-search": {
					const path = rest.trim();
					if (!path) {
						ctx.ui.notify("Usage: /uc harness-search <search.json>", "error");
						return;
					}
					try {
						const parsed = JSON.parse(readFileSync(path, "utf8")) as {
							root?: unknown;
							branches?: unknown;
							scores?: unknown;
							iterations?: unknown;
							exploration?: unknown;
							maxNodes?: unknown;
						};
						if (
							!parsed ||
							typeof parsed.root !== "string" ||
							!parsed.root.trim() ||
							!parsed.branches ||
							typeof parsed.branches !== "object" ||
							!parsed.scores ||
							typeof parsed.scores !== "object"
						) {
							throw new Error("expected root, branches, and scores");
						}
						const branches = parsed.branches as Record<string, string[]>;
						const scores = parsed.scores as Record<string, number>;
						const search = new HarnessFlowMcts(
							(harness) =>
								Array.isArray(branches[harness]) ? branches[harness].map(String) : [],
							(harness) => Number(scores[harness] ?? 0),
							typeof parsed.exploration === "number" ? parsed.exploration : undefined,
							typeof parsed.maxNodes === "number" ? parsed.maxNodes : undefined,
						);
						const report = search.search(
							parsed.root,
							typeof parsed.iterations === "number" ? parsed.iterations : undefined,
						);
						ctx.ui.notify(formatHarnessFlowReport(report), "info");
					} catch (err) {
						ctx.ui.notify(
							`HarnessFlow failed: ${err instanceof Error ? err.message : String(err)}`,
							"error",
						);
					}
					return;
				}
					default:
					// ponytail: F28 — "/uc submti" used to dump help identically to
					// "/uc help", so typos looked like success. Flag unknown input.
					// (Empty input maps to "help" at parse time — only genuine
					// unknown words reach this warning path.)
					ctx.ui.notify(
						[
							...(parts[0] && !SUBCOMMANDS.includes(parts[0])
								? [`Unknown subcommand "${parts[0]}".`, ""]
								: []),
							"UC Orchestrator — distributed AI coding orchestration",
							"",
							"  /uc submit <description>       Submit a task",
							"  /uc status [task-id]           Check task status",
							"  /uc cancel <task-id> [<st-id>] Cancel task or subtask",
							"  /uc pause <task-id>            Pause after current wave",
							"  /uc resume <task-id>           Resume a paused or failed task",
							"  /uc search <query>             Search across indexed repos",
							"  /uc schedule [trigger|add|remove] Scheduler status / actions",
							"  /uc harness <tier> <task>      NanoHarness component plan",
							"  /uc behavior [task-id]         Behavioral phase fingerprint",
							"  /uc harvest <turns.json>       Cluster recorded turns into episodes",
							"  /uc rise <diagnostics.json>    RiseHarness flipping-task diagnosis",
							"  /uc evolve <proposal.json>     Governed self-evolution gate check",
							"  /uc xreposkill <traces.json>   Cross-repo skill candidates and profile",
							"  /uc exlabel <candidates.json>  ExLabel task/test curation verdicts",
							"  /uc t1 <tokens.json>           T1 token-exact batch and SAT clip",
							"  /uc rst <seed.json>            RST recursive task synthesis report",
							"  /uc didpo <samples.json>       DiDPO sub-diff credit and A2 credit",
							"  /uc lightning <samples.json>   Self-Harness weaknesses and proposals",
							"  /uc tokencredit <facts.json>   OPSD communication/rubric token credit",
							"  /uc pnp <artifacts.json>       PnP process reward and release gates",
							"  /uc infrar <input.json>        Memory model, compiler TCB, and MFU RSI",
							"  /uc swarm <swarm.json>         Cooperative agent discovery metrics",
							"  /uc trigrpo <nodes.json>       Three-group tree credit advantages",
							"  /uc trigrpo-sibling <json>     Sibling-expanded TriGRPO token credit",
							"  /uc sinkflex <input.json>       SINKFLEX attention, MAGPIE, PTA-IRT",
							"  /uc harness-search <json>       HarnessFlow MCTS refinement search",
							"  /uc help                       Show this help",
							"",
							"Shortcuts:",
							"  Ctrl+T         Subtask tree overlay",
							"  Ctrl+Shift+T   Task list overlay",
							"  Ctrl+Shift+F   Jump to first failed subtask",
							"",
							"In-overlay keys:",
							"  ↑↓/jk nav · Enter expand/detail · / filter · Esc close",
							"  Task list:  c cancel (2×) · p pause · r resume · n next-failed · N prev-failed · y copy id · Y copy err · t subtask tree",
							"  Subtask tree:  R retry · o expand/collapse all · n next-failed · p prev-failed · d task detail · y copy id · Y copy err/result",
							"  / filter matches id, description, status, deps, error/result text, and declared files",
						].join("\n"),
						parts[0] && !SUBCOMMANDS.includes(parts[0]) ? "warning" : "info",
					);
					return;
			}
		},
	});

	// ── LLM-callable tools ─────────────────────────────────────
	registerMemoryTools(pi, bridge);
	registerTaskTools(pi, bridge, orchestrator);
	registerIndexTools(pi, bridge);
	registerFileTools(pi, bridge);
	registerWorkerTools(pi, bridge);
	registerSchedulerTools(pi, bridge);
	registerDeepSeekWebTools(pi);
	if (metaSkillAdapterEnabled()) {
		pi.registerTool({
			name: "uc_skill_adapt",
			label: "UC Skill Adapt",
			description:
				"Rewrite a skill document with the execution contract needed by the target executor tier. " +
				"Flagship keeps the body, mid adds three execution sections, small adds all four.",
			parameters: pi.zod.object({
				tier: pi.zod.enum(["flagship", "mid", "small"]).describe("Target executor tier"),
				name: pi.zod.string().describe("Skill name"),
				body: pi.zod.string().describe("Skill markdown body"),
			}) as never,
			async execute(_id, params: unknown) {
				const p = params as { tier: ExecutorTier; name: string; body: string };
				try {
					const adapted = new MetaSkillAdapter().rewrite(
						{ name: p.name, body: p.body },
						p.tier,
					);
					return { content: [{ type: "text" as const, text: adapted.body }] };
				} catch (err) {
					return {
						content: [{
							type: "text" as const,
							text: `Skill adapt error: ${err instanceof Error ? err.message : String(err)}`,
						}],
						isError: true,
					};
				}
			},
		});
	}
}
