# Memory provenance contract (draft)

Status: **draft; phase 1 (explicit tag round-trip) implemented** (2026-12-12).
This is the prerequisite for ledger #129 (MixUA scope and risk fence) and #110
(MEMOIR usage statistics); both are `needs-contract` in
`python/ultimate_coders/agent/wiring_triage.py` because no memory record today
says where it came from or how risky it was when it was learned.

## Why a contract is needed

The MixUA guard (`MixUaScopeGuard`) decides whether one memory may be recalled
into one task. It needs, per memory, a `Scope` (`user-agent`, `user`, `agent`,
`global`), a `RiskTier`, and the owning user/agent id; per task, the recalling
identity and the task's risk tier. MEMOIR additionally needs per-record recall
counts to drive UCB exploration and the offline sleep merge.

Today neither store carries that information:

| Store | What it records today | Missing |
| --- | --- | --- |
| KV memory (engine `read_memory`/`write_memory`) | `key_scope` (storage layer), `key`, `content`, `content_type`, `source_agent`, `importance`, free-form `tags` | ownership scope, risk tier, usage |
| Hy-Memory coding memory (`CodingMemory`) | `user_id`, `workspace_id`, `branch`, extracted facts/experiences | risk tier, agent id, usage |
| OMP memory bridge | passes `tags` on write | no read-side filtering |

Two concrete gaps were verified while drafting this. The first is now fixed
in phase 1: `engine_mcp._write_memory` forwards caller `tags`, and
`engine_mcp._read_memory` returns them when `include_tags` is set (default
off, so existing reads are byte-identical). The second remains: no record
carries a default provenance set or a read-side filter yet.

## Contract v0: provenance rides the existing KV `tags`

No schema change, no second database. A writer MAY append namespaced tags:

```
uc.scope=user-agent|user|agent|global     # default: global
uc.risk=low|medium|high|critical          # default: unknown
uc.user=<id>                              # required for user / user-agent
uc.agent=<id>                             # required for agent / user-agent
uc.usage.recalls=<int>                    # phase 3, #110
uc.usage.last=<epoch_ms>                  # phase 3, #110
```

Rules:

1. Precedence is explicit parameter > tag > default. A caller that passes a
   full `TaskContext` does not depend on tags at all.
2. An untagged record is **visible** and marked `provenance=unknown`. It is
   never fenced, so enabling the guard changes no existing recall until a
   record is explicitly tagged.
3. A malformed tag value is ignored with a debug log; it never raises and
   never hides a memory.
4. Writers add provenance tags only while `UC_MIXUA_SCOPE_GUARD` is on, and
   preserve every tag the caller already supplied.
5. Tags are advisory metadata, not an authorization boundary. The guard
   reduces the chance of a low-risk shortcut leaking into a high-risk task; it
   is not an access-control system.

## Where it is enforced

| Stage | Path | Work |
| --- | --- | --- |
| write | `engine_mcp._write_memory` | forward `tags` (phase 1 done); `TaskContext`-derived defaults pending |
| write | `LongTermMemory.write` / `ShortTermMemory.write` | accept the provenance tags callers pass today |
| write | OMP `memory-bridge.ts` | already forwards `tags`; add the namespaced defaults |
| read | `engine_mcp._read_memory` | return tags via `include_tags` (phase 1 done); filter pending |
| read | `LongTermMemory.search(context=...)` | filter through `MixUaScopeGuard` |
| read | Hy-Memory `recall` (coding memory) | filter returned facts on client-side metadata |
| context | worker | risk tier from the routed attempt; identity from worker/project config |

The guard itself does not change: `MixUaScopeGuard.evaluate(records, context)`
already returns a `ScopeReport` with per-record reasons and an isolation ratio.

## Rollout stages (each independently reversible)

1. **Dark write** - stamp provenance tags on writes, filter nothing. Proves the
   tag round-trip without changing recall.
2. **Shadow filter** - evaluate the guard, log/emit would-block counts, return
   every record unchanged. Measures the real fence rate before enforcement.
3. **Enforce** - drop the records the guard blocks, report counts by reason.

Every stage is behind `UC_MIXUA_SCOPE_GUARD`; flag off writes no tag and filters
nothing, so the prompt and the memory contents are byte-identical to today.

## Observability and tests

- Envelope/debug fields: `memory_provenance` with `tagged`, `untagged`,
  `blocked` and a reason histogram; counts only, never content.
- Phase 1 tests: tag round-trip through `engine.write_memory`/`read_memory`;
  unknown tag ignored; malformed risk value ignored; flag off writes no tag.
- Phase 2 tests: shadow report equals what enforcement would block; no record
  is dropped in shadow.
- Phase 3 tests: a low-risk memory is blocked from a high-risk task; a
  same-risk or higher-risk memory passes; identity mismatch blocks.

## Compatibility and rollback

- Tags are additive: older readers ignore unknown tags, and old records keep
  working as `provenance=unknown`.
- No migration is required; there is no new store and no new service.
- Rolling back is unsetting the flag. Tags already written stay inert.

## Phase 1 implementation (done)

The MCP adapter now round-trips explicit tags: `write_memory` accepts a
`tags` string array and forwards it to `Engine.write_memory`; `read_memory`
accepts `include_tags` and appends `Tags: ...` only when asked. A non-list
`tags` value is ignored rather than raising, and omitting `include_tags`
keeps the old content-only reply. This covers the explicit-parameter half of
precedence rule 1; automatic namespaced defaults, shadow filtering and usage
counters remain open.

## Open decisions (need an owner before implementation)

1. **Identity source** - worker id, project owner, or explicit
   `UC_MEMORY_USER_ID` / `UC_MEMORY_AGENT_ID`. A worker id is stable but is not
   a user; a project owner is stable but is not an agent.
2. **Risk source** - the per-attempt routed risk (`_model_router.route_subtask`)
   is available in the worker; the MCP server has no task context at all.
3. **Hy-Memory metadata** - whether the external service preserves unknown
   metadata fields on `remember` and returns them on `search`; must be verified
   against the pinned `hy-memory` version before relying on it.
4. **Usage counters** - writing on every recall is a write amplification cost;
   sampled counting or a sidecar index may be preferable.
5. **Read API shape** - return tags to the caller, or filter inside the MCP
   server. Returning them is more useful and more invasive.

## Non-goals

- No second memory authority, no new database, no change to Hy-Memory's own
  user/workspace/branch scoping.
- Does not implement #129 or #110; it defines the inputs those wirings need.
