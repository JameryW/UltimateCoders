# V24 Architecture Upgrade Map

This map records the v24 upgrades requested in the architecture ledger
(eighteenth period, items #103–#108). The additions are opt-in libraries:
two Rust modules in `uc-engine`, four Python components, and no new
service, database migration, scheduler, container runtime, or live route.
Every feature flag defaults off.

## Status

| Area | Modules | Flag | Wired at | State |
| --- | --- | --- | --- | --- |
| Three-tier KV residency | `crates/uc-engine/src/triple_kv_manager.rs`, `crates/uc-python/src/kv.rs`, `python/ultimate_coders/agent/kv_residency.py` | `UC_KV_RESIDENCY` | harness prefix-cache residency projection | wired (opt-in) |
| Task-adaptive code views | `python/ultimate_coders/search/adaptive_code_view.py` | `UC_ADAPTIVE_CODE_VIEW` | worker `_build_search_context`, task-kind routed views | wired (opt-in) |
| Prompt-injection relative fence | `crates/uc-engine/src/planters_fence.rs`, `crates/uc-python/src/planter.rs`, `python/ultimate_coders/agent/planters_fence.py` | `UC_PLANTERS_FENCE` | engine MCP tool listing + dispatch | wired (opt-in) |
| Adversarial speculative reasoning | `python/ultimate_coders/agent/adv_spec_reasoner.py` | `UC_ADV_SPEC_REASONER` | local harness critical-turn resample | wired (opt-in) |
| Differential bisect fuzzing | `python/ultimate_coders/acceptance/diff_bisect_fuzzer.py` | `UC_DIFF_BISECT_FUZZER` | orchestrator failed-task graph bisect | wired (opt-in) |
| Latent-space context grafting | `python/ultimate_coders/search/cache_graft.py` | `UC_CACHE_GRAFT` | worker `_build_search_context` document budget | wired (opt-in) |

## Three-tier KV residency (#103)

`triple_kv_manager.rs` models a GPU → DRAM → SSD block hierarchy. Each
`access` reports the hit tier, reused suffix tokens, recomputed tokens,
evictions, and whether the block was refilled from SSD. GPU overflow is
demoted oldest-first to DRAM, DRAM overflow to SSD, and SSD overflow is
dropped. A hit below GPU is promoted back to GPU while preserving the
suffix that was already cached. The module is an in-memory planner; it does
not allocate or move real KV blocks.

**Production wiring (local harness projection).** The harness already records
the provider's `prompt_tokens`/`cached_tokens` prefix-cache sample per turn.
With `UC_KV_RESIDENCY` set, `kv_residency.py` splits each prompt into blocks
(`UC_KV_BLOCK_TOKENS`, default 1024) and feeds those observed counts into
`PyTripleKvManager`, the PyO3 binding of the Rust planner. Each turn emits a
`kv_residency` event with the projected hit tiers, reused/recomputed tokens,
evictions, SSD refills and resident blocks, and the final envelope carries the
samples. GPU/DRAM/SSD capacities are configurable
(`UC_KV_GPU_BLOCKS`/`UC_KV_DRAM_BLOCKS`/`UC_KV_SSD_BLOCKS`). This is a
projection over measured cache usage for operators; it never allocates,
moves or evicts a real KV block. Without the rebuilt extension the projector
is unavailable and only the raw `prefix_cache` sample is recorded. With the
flag off no projection runs and the envelope is unchanged.

## Task-adaptive code views (#104)

`adaptive_code_view.py` routes a task to one of five code representations:
AST, call graph, dependency view, documentation, or a hybrid view. The
router selects the task's preferred views, scores candidates by lexical and
symbol relevance, and trims to a token budget. When the preferred views do
not fit, it degrades deterministically to the smallest useful view rather
than dropping all context.

**Production wiring (worker context assembly).** `Worker._build_search_context`
now calls `classify_task` on the subtask description and routes through the
module under `UC_ADAPTIVE_CODE_VIEW`. The classifier is lexical and
deterministic: security wording wins over tests, tests over faults, and
everything else is a general edit. Each retrieval hit becomes a
`CodeCandidate.from_snippet`, which derives the views the snippet can actually
render — a definition line is required for AST, a call site for call graph,
import lines for dependencies, a documentation suffix for docs — plus the
cheapest projection's token estimate, instead of assuming every hit supports
every view.

For fault localisation the worker renders AST and dependency projections;
security tasks get call sites then AST; test reproduction keeps the hybrid
snippet and documentation excerpt; a general edit keeps the hybrid snippet.
`render_view` keeps the signature, call sites, imports, or opening paragraph
as appropriate, so the prompt carries the signals the task needs without the
whole snippet. The final block is enforced against
`UC_CONTEXT_BUDGET_TOKENS`, and duplicate projections are skipped. When the
adaptive block is produced it is the shaping policy and Rivet is skipped;
if it produces nothing, the Rivet/legacy path below it still runs. With the
flag off, the block is byte-identical to the previous rendering.

## Prompt-injection relative fence (#105)

`planters_fence.rs` models the PlanTERS relative-safety fence. A first read
of untrusted external content permanently taints the session and revokes
every injectable or side-effect tool; read-only tools remain available.
Privileged calls are denied unless a human-review request for that specific
tool has been approved, and review requests are bounded by a deterministic
approval budget. The invariant is monotone: once tainted, the session never
returns to an untainted state.

**Production wiring (engine MCP tool surface).** `engine_mcp.py` is the MCP
server sandbox agents use for repository search, shared memory, the
CONTEXT ontology, and the optional DeepSeek Search/Fetch tools. Every
advertised tool now has an explicit PlanTERS class:
`search_code`/`read_memory`/`recall_coding_memory` and the ontology reads are
read-only; DeepSeek search and fetch are injectable untrusted reads; the two
memory writes are side effects. A `PlanterFence` instance is process-local,
which matches one MCP server per agent session.

Before a tool is advertised or dispatched, the gate asks the fence for a
decision, so after the first web read the injectable and side-effect tools
disappear from `list_tools` and are denied by `call_tool`; read-only tools
continue to work. An unclassified future tool is denied rather than silently
treated as read-only. `UC_PLANTERS_APPROVED_TOOL` names one operator-approved
tool for the non-interactive MCP process (validated against the tool map), and
`UC_PLANTERS_APPROVAL_BUDGET` bounds that pre-approval budget (default 3).
`PyPlanterFence` exposes the Rust policy through PyO3; a deterministic Python
mirror enforces the same rules when the extension was not rebuilt, so the
fence never degrades to allow-all. With `UC_PLANTERS_FENCE` unset,
`list_tools` and `call_tool` are byte-identical to the previous server.

## Adversarial speculative reasoning (#106)

`adv_spec_reasoner.py` plans restarts for critical reasoning forks. A
`DraftModel` exposes only the small trainable fraction used by the
adversarial draft (0.06–0.28% of parameters). `should_restart` requires a
critical fork with both low confidence and high entropy; `plan` emits the
restart decisions and aggregate density. The module does not train or call
a model; it only computes the restart policy.

**Production wiring (local harness).** The local harness already has the
provider signals the policy needs. With `UC_ADV_SPEC_REASONER` set it also
requests token logprobs, derives the published inputs deterministically —
entropy proxy `-mean(logprob)` and confidence `exp(mean(logprob))` — and
marks a turn critical when its tool call is `write_file`, `run_command` or
`done`, or when it is the final no-tool answer. `should_restart` is then
consulted before the turn's tool calls are applied; on a restart the same
prompt is resampled and the discarded first response is never executed.
`UC_ADV_SPEC_MAX_RESTARTS` bounds resamples per turn (default 2, clamp 0–5).
Each restart emits a `reasoning_restart` event with its entropy/confidence,
and the final envelope carries `adv_spec_reasoner` fork/restart counts. A
provider that returns no logprobs, or rejects the `logprobs` parameter, is
left on the legacy path with no invented score. With the flag off the
harness requests exactly the logprobs it did before and the envelope is
unchanged.

## Differential bisect fuzzing (#107)

`diff_bisect_fuzzer.py` builds a `ComputationGraph`, topologically orders
it, and bisects a failing graph to the first divergent node. `EmbersMutator`
generates defect-guided mutations and `FuzzCampaign` records pass/fail
triage across cases. The module is a deterministic test-planning helper and
does not execute workloads or collect real compiler traces.

**Production wiring (orchestrator failed-task diagnosis).** A failed task is
already a computation graph: each subtask is a node and `depends_on` is an
edge. On the transition to `FAILED`, `Orchestrator._update_task_status` builds
that graph in dependency order and runs the module's graph bisector. Completed
nodes are passes, failed nodes are divergences, and pending independent
branches are treated as not-yet-run rather than failures, so the report names
the first divergent subtask with its dependency path and confidence. The
orchestrator logs the result and records one `task_failure_bisect` event with
the same payload; a repeated status update does not report the same failure
twice, and a dependency cycle or missing node skips the report instead of
inventing a root cause. Only the graph-bisection half of the module is used;
the fuzzer and mutator remain planning helpers. With
`UC_DIFF_BISECT_FUZZER` off the failure path is unchanged.

## Latent-space context grafting (#108)

`cache_graft.py` plans latent document grafts. `CacheGraftPlanner.graft`
selects documents under a token budget and reports projected memory,
throughput, and TTFT metrics. `offload_layers` sorts lookup-table layers by
prefetch deadline and offloads them until the host-memory target is met,
reporting the offloaded layer ids and deadlines. The planner does not read
or write real KV cache or NVMe devices.

**Production wiring (worker context assembly).** `Worker._build_search_context`
runs the deterministic half of the planner before any shaping. Retrieval hits
become `Document` records in score order with a four-characters-per-token
estimate; `CacheGraftPlanner.graft` selects them under
`UC_CONTEXT_BUDGET_TOKENS`, drops documents past the tail, and truncates the
one that straddles the budget. The worker uses only that budget decision and
the reported `total_graft_tokens`/projected host-memory figure for its debug
log — no embedding, KV block or device is touched. Adaptive code views, Rivet
and the legacy renderer all run on the grafted list, so the total document
budget holds even when none of the shapers is enabled. With
`UC_CACHE_GRAFT` unset the entry list and prompt are byte-identical to
before.

## Verification

Verification performed on 2026-11-24:

```bash
.venv/Scripts/python.exe -m pytest tests/python -k v24 -q --no-cov
# 40 passed, 4382 deselected

.venv/Scripts/python.exe -m ruff check \
  python/ultimate_coders/search/adaptive_code_view.py \
  python/ultimate_coders/agent/adv_spec_reasoner.py \
  python/ultimate_coders/acceptance/diff_bisect_fuzzer.py \
  python/ultimate_coders/search/cache_graft.py \
  tests/python/test_v24_*.py
# All checks passed

cd packages/uc-orchestrator && \
  bun test src/rl src/skills src/harvest src/harness src/telemetry
# 192 pass, 0 fail

cargo test -p uc-engine --lib
# 860 passed; 0 failed; 0 ignored
```

On Windows the Rust test harness needs `CARGO_PROFILE_DEV_DEBUG=0` and a
workspace-local `TEMP`/`TMP` directory. `cargo fmt -p uc-engine -- --check`
is clean.

## Non-goals

- `triple_kv_manager` does not allocate or move real KV blocks; the harness
  feeds it measured prompt/cache counts for a projection only.
- `adaptive_code_view` does not fetch files; callers provide candidates and
  snippets, and `render_view` only projects the supplied text.
- `planters_fence` is not an OS sandbox or a real human-review service; the
  MCP wiring uses an operator-supplied pre-approval.
- `adv_spec_reasoner` does not train or serve a model.
- `diff_bisect_fuzzer` does not execute workloads or read compiler logs; the
  orchestrator supplies the task's subtask graph.
- `cache_graft` does not touch real KV cache or NVMe hardware; the worker
  calls only its document-budget planner.
