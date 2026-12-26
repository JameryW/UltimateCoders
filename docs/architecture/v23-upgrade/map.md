# V23 Architecture Upgrade Map

This map records the v23 upgrades requested in the architecture ledger
(seventeenth period, items #97–#102). The additions are opt-in libraries:
four Rust modules in `uc-engine`, two Python components, and no new
service, database migration, scheduler, container runtime, or live route.
Every feature flag defaults off.

## Status

| Area | Modules | Flag | Wired at | State |
| --- | --- | --- | --- | --- |
| Sandbox residency virtualisation | `crates/uc-engine/src/tenon_residency.rs`, `crates/uc-python/src/tenon_residency.rs` | `UC_TENON_RESIDENCY`, `UC_TENON_BUDGET_MB`, `UC_TENON_MAX_OVERSUBSCRIPTION` | parallel workflow residency admission | wired (opt-in) |
| MCP germline isolation | `crates/uc-engine/src/germline_mcp.rs`, `crates/uc-python/src/germline_mcp.rs` | `UC_GERMLINE_MCP`, `UC_GERMLINE_MCP_POLICY_JSON` | MCP tool-dispatch payload-label isolation with fork release | wired (opt-in) |
| Causal privilege minimisation | `crates/uc-engine/src/prism_agentcap.rs`, `crates/uc-python/src/prism_agentcap.rs` | `UC_PRISM_AGENTCAP`, `UC_PRISM_AGENTCAP_POLICY_JSON` | local harness pre-dispatch minimized-role tool gate | wired (opt-in) |
| Shadow MCP routing | `python/ultimate_agents/agent/shadow_mcp_router.py` | `UC_SHADOW_MCP_ROUTER` | MCP polling guard + SODS gate with outcome feedback (shadow/enforce) | wired (opt-in) |
| Skill intent auditing | `python/ultimate_agents/search/skill_intent_scanner.py` | `UC_SKILL_INTENT_SCANNER` | worker skill-card injection gate | wired (opt-in) |
| Metal command scheduling | `crates/uc-engine/src/metal_scheduler.rs` | n/a (library) | cross-node execution; no engine caller yet | library only |

## Sandbox residency virtualisation (#97)

`tenon_residency.rs` models the two-timescale TenonAgent admission policy.
`TenonResidency::plan` keeps `Active` and `ToolCall` sessions materialised,
de-materialises idle sessions, and rejects the newest active overflow when
the materialised memory exceeds the budget multiplied by the configured
oversubscription. The plan reports admitted/rejected sessions, total
materialised MB, and the resulting oversubscription. The module is a pure
planner; it does not create or destroy real sandboxes. The Python worker
consumes `PyTenonResidency` when `UC_TENON_RESIDENCY` is set: every parallel
group step must declare a positive `agent_config["tenon_memory_mb"]`, the
subtask's `agent_config["tenon_residency"]` (or `UC_TENON_BUDGET_MB` /
`UC_TENON_MAX_OVERSUBSCRIPTION`) sets the policy, and the `tenon residency`
progress event reports admitted/rejected sessions and materialized MB. Only
all-admitted groups keep `asyncio.gather`; rejected groups fall back to
sequential execution. A missing binding or planner exception also falls back
to sequential execution. These are caller-declared memory demands, not a live
RSS measurement, and sequential fallback does not materialize real sandboxes.

## MCP germline isolation (#98)

`germline_mcp.rs` represents a pool of data-free germline processes.
`GermlinePool::execute` forks a transient copy for a `ToolInvocation`,
filters the payload to the labels authorised for that invocation, records
denied keys, and returns an isolated execution plan. `release` reclaims the
fork. A pool at capacity returns `PoolExhausted`; a fork never reuses
another fork's id. The module does not spawn operating-system processes. The
Python engine MCP server consumes `PyGermlinePool` when `UC_GERMLINE_MCP` is
set: `UC_GERMLINE_MCP_POLICY_JSON` maps tool names to authorized argument
labels and sinks; each call filters the actual arguments through `execute`,
logs denied labels, releases the fork in `finally`, and fails closed on
missing/invalid policy or pool exhaustion. The values sent to Rust are only
label keys (encoded placeholder payload); delivered keys filter the original
Python arguments, preserving their types.

## Causal privilege minimisation (#99)

`prism_agentcap.rs` contains `PrismMinimizer`, which keeps required tools
and tools whose counterfactual necessity reaches the threshold, reports the
compression ratio and the maximum blast radius of the retained set, and
drops the rest. `CapabilityIssuer` creates child tokens whose budget and TTL
can only shrink relative to the parent, while `AgentCapVerifier` checks
revocation, expiry, session, tool, and requested budget before use. The
module is a policy model, not an authorisation server. The Python local
harness consumes `PyPrismMinimizer` when `UC_PRISM_AGENTCAP` is set: a
caller-supplied role policy is minimized once, each real tool call is checked
against the kept set, removed/unlisted tools are emitted as flagged events,
and `UC_PRISM_AGENTCAP_ENFORCE` blocks them before dispatch. When the policy
includes `capability` (`session_id`, `budget`, `ttl_seconds`, optional
`budget_by_tool`), the harness issues root capability tokens for kept tools,
verifies a budgeted child token on each call through `PyCapabilityIssuer` /
`PyAgentCapVerifier`, and applies the same audit/block mode to expiry,
revocation, and budget exhaustion.

## Shadow MCP routing (#100)

`shadow_mcp_router.py` scores `ToolCandidate`s with the SODS combination of
task preservation, operation pressure, and route geometry drift. Shadowed
or disallowed candidates are blocked. Security-critical and audit-required
tools are mandatory: if one is shadowed, the whole route is rejected rather
than silently skipped. `PollingGuard` applies exponential backoff to
repeated state digests and stops at a monotone completion bound.

The MCP server now closes the feedback loop: after each call it records the
observed success/failure in a bounded per-tool window, and `_sods_features`
blends that online success rate with the PlanTERS tool class when scoring
`task_preservation`. This is deterministic outcome feedback, not a trained
feature model; the other two SODS components remain the documented proxies.

## Skill intent auditing (#101)

`skill_intent_scanner.py` combines static regular-expression rules,
sandbox dynamic signals, and optional LLM review into a deterministic risk
score. `SkillIntentScanner::scan` reports findings and a malicious flag at
the configured threshold. `TaskletLedger` maps each generated line back to
the planning and build prompts that produced it and exports a line-level
ADR. The module does not execute skills or call a model.

## Metal command scheduling (#102)

`metal_scheduler.rs` schedules parallel and serial `MetalCommand`s across
Apple Silicon nodes, reporting assignments, makespan, and throughput.
`CrossProviderReview` requires at least two distinct providers and treats
coverage of injected defects as the provenance signal. `CollusionMonitor`
records approval decisions and reports a lock-step approval score based on
repeated evidence digests. The module is an in-memory scheduler; it does not
connect to Mac nodes or run commands.

## Verification

Verification performed on 2026-11-24:

```bash
.venv/Scripts/python.exe -m pytest tests/python -k v23 -q --no-cov
# 20 passed, 4362 deselected

.venv/Scripts/python.exe -m ruff check \
  python/ultimate_agents/agent/shadow_mcp_router.py \
  python/ultimate_agents/search/skill_intent_scanner.py \
  tests/python/test_v23_*.py
# All checks passed

cd packages/uc-orchestrator && bun test src/rl src/skills src/harvest src/harness src/telemetry
# 192 pass, 0 fail

cargo test -p uc-engine --lib
# 840 passed; 0 failed; 0 ignored
```

On Windows the Rust test harness needs `CARGO_PROFILE_DEV_DEBUG=0` and a
workspace-local `TEMP`/`TMP` directory. `cargo fmt -p uc-engine -- --check`
is clean.

## Non-goals

- `tenon_residency` does not materialise or destroy real sandboxes.
- `germline_mcp` does not spawn processes; callers supply the execution
  environment.
- `prism_agentcap` is not an authorisation server and does not issue real
  tokens.
- `shadow_mcp_router` does not call MCP servers; it only decides routing.
- `skill_intent_scanner` does not execute third-party skills.
- `metal_scheduler` does not connect to Apple Silicon nodes.

## Production wiring (#101)

`UC_SKILL_INTENT_SCANNER` audits caller-supplied skill cards before the skill
curriculum can inject one. `Worker._apply_skill_card` scans the card's trigger,
procedure, and verification text with the deterministic static rules, plus any
`skill_dynamic_signals` / `skill_llm_signals` lists on the subtask config. A
card at or above the scanner threshold is rejected with
`skill_status="rejected_intent"` and never reaches the prompt; a card set
skips malicious entries and chooses among the safe remainder. The scan is
fail-open only when the flag is off, and the curriculum flag still gates
whether cards are used at all.
