# Agent modes and the general-agent product model

UltimateCoders is a general-purpose, distributed agent runtime. Software
delivery remains the default workload because it is the most demanding
end-to-end use case: isolated workspaces, reproducible tests, merge-time
arbitration and evidence promotion. The same control plane now also carries
personal, research and automation work.

## Three independent axes

Keep these concepts separate in code, APIs and product copy:

| Axis | Question | Examples |
| --- | --- | --- |
| **Agent kind** | What outcome is the user asking for? | `coding`, `personal`, `research`, `automation` |
| **Adapter** | Which execution harness runs the work? | Codex, Claude Code, Grok Build, local harness |
| **Worker capability** | Where can it run safely? | repository scope, tool access, sandbox policy, model capacity |

Agent kind is not a model name and not a new Rust service. It is a small
product-level profile that shapes planning guidance, default instructions and
the prompt framing while reusing the existing Gateway, Worker, Memory, event
and audit layers.

## Built-in profiles

The canonical catalogue lives in
`python/ultimate_coders/agent/agent_kinds.py` and is served to clients at
`GET /dashboard/api/agent-kinds`.

| Kind | Outcome | Repository required | Default memory scope | Guardrail |
| --- | --- | --- | --- | --- |
| `coding` | Change, verify and deliver software | yes | `project` | Existing worktree, test and merge contracts apply |
| `personal` | Help one person plan, write, organize or act | no | `personal` | Do not touch code or take irreversible actions unless explicitly asked |
| `research` | Gather, compare and synthesize evidence | no | `research` | Separate observation from inference and state missing evidence |
| `automation` | Execute a bounded tool/workflow outcome | no | `automation` | Confirm destructive or externally visible side effects not already authorized |

Aliases `code`/`developer` map to `coding`; `assistant`/`general` map to
`personal`; `workflow` maps to `automation`. Unknown values are rejected by the
HTTP API and Orchestrator rather than silently executed as coding tasks.

## Contract and propagation

`Task` and `Subtask` carry an `agent_kind` field, defaulting to `coding`.
`Task.to_dict()`/`Task.from_dict()` preserve it across checkpoints. The
Orchestrator resolves the kind once per submission and:

1. writes `agent_kind` on the Task and every generated Subtask;
2. applies the profile to each Subtask's `agent_config` (including
   `agent_kind` and a profile `append_system_prompt`) without overriding
   explicit adapter, tool or model settings;
3. tailors LLM decomposition guidance for non-coding tasks;
4. passes the profile through the existing NATS subtask config and checkpoint
   round-trips, so Workers reconstruct the same profile.

Workers resolve the effective kind in this order: step config
`agent_kind` → subtask `agent_config.agent_kind` → `Subtask.agent_kind` →
`coding`. Coding tasks use the existing prompt template byte-for-byte. Other
kinds use the neutral `GENERAL_TASK_TEMPLATE`. A step may override the kind
for mixed workflows; its profile prompt replaces a previously applied built-in
profile prompt while preserving user-supplied additions.

## Entry points

- **Dashboard composer / REST**: `POST /dashboard/api/tasks/submit` accepts
  `agent_kind`. Non-coding tasks may leave `project_id` empty. The dashboard
  submits non-coding kinds through this route and keeps coding on gRPC-Web.
- **Orchestrator**: `submit_task(..., agent_kind="personal")` or
  `agent_config={"agent_kind": "personal"}`. This also covers NATS
  `uc.task.submit` because the NATS worker forwards `agent_config`.
- **gRPC TaskService / proto**: `SubmitTaskRequest` does not yet carry a
  first-class kind field. Native gRPC submissions are coding tasks unless the
  caller uses the dashboard REST route or NATS path above. Adding a proto field
  requires extending the governance submission record/outbox together with the
  generated clients; it is a deliberate follow-up rather than a silent wire
  change.

## What this is not yet

- A profile is not a hard permission boundary. Tool allowlists, egress policy,
  credential leases and sandbox enforcement remain worker/sandbox controls.
- `default_memory_scope` is declarative metadata today. Per-user personal
  memory isolation, long-lived personal sessions and personal-data retention
  policies are follow-up work before multi-tenant personal deployments.
- Existing coding-specific checks remain opt-in or gated by configuration;
  non-coding use should disable repository-oriented verification commands
  rather than pretend a research answer passed a code test.
