# Memory provenance contract (draft)

Status: **draft; phase 1 (explicit tag round-trip and automatic defaults), phase 2
(MCP shadow filter) and phase 3 (MCP enforcement) implemented** (2026-12-12).
This is the prerequisite for ledger #129 (MixUA scope and risk fence) and #110
(MEMOIR usage statistics). #129 is now registered as the partial
memory-scope-shadow wiring (MCP reads only); #110 is still `needs-contract` in
`python/ultimate_coders/agent/wiring_triage.py` because per-record recall counts
are not written yet, and the OMP / Rust recall paths still need the same task
context.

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
| write | `LongTermMemory.write` / `ShortTermMemory.write` | stamp namespaced defaults through `provenance.apply_provenance` (phase 1b done) |
| write | OMP `memory-bridge.ts` | already forwards `tags`; add the namespaced defaults |
| read | `engine_mcp._read_memory` | tags via `include_tags` (phase 1); shadow log (phase 2); enforce flag (phase 3) |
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
precedence rule 1; the automatic namespaced defaults are phase 1b below, and
shadow filtering is phase 2.

## Phase 1b implementation (automatic defaults, done)

`python/ultimate_coders/memory/provenance.py` gives the Python memory writes the
defaults the contract asks for. With `UC_MIXUA_SCOPE_GUARD` on,
`LongTermMemory.write` and `ShortTermMemory.write` append any missing
`uc.scope` / `uc.risk` / `uc.user` / `uc.agent` tag from `UC_MEMORY_SCOPE`
(default `global`), `UC_MEMORY_RISK` (default `unknown`), `UC_MEMORY_USER_ID`
and `UC_MEMORY_AGENT_ID`. An explicit tag always wins, a malformed value falls
back to the default instead of raising, and with the flag off the tag list is
returned unchanged (including `None`), so the engine call is byte-identical.
Readers do not consult these tags yet: this is the dark-write half.
`tests/python/test_memory_provenance.py` pins the default, the environment
override, the explicit-tag precedence, the malformed-value fallback and the
flag-off pass-through.

## Phase 2 implementation (shadow, done)

`engine_mcp._read_memory` now runs `MixUaScopeGuard` over a single record when
`UC_MIXUA_SCOPE_GUARD` is on and the explicit task identity is configured:
`UC_MEMORY_USER_ID`, `UC_MEMORY_AGENT_ID` and `UC_MEMORY_RISK` (low / medium /
high / critical). It parses `uc.scope`, `uc.risk`, `uc.user` and `uc.agent`
from the entry tags; missing or malformed provenance makes the record unknown,
which is always visible. A would-block is logged with the guard's reason, but
the content is returned unchanged: this stage measures the fence, it does not
enforce it. No context means no check, so flag-on deployments without the
identity variables behave exactly as before.

## Phase 3 implementation (MCP enforcement, done)

`UC_MIXUA_SCOPE_GUARD_ENFORCE=1` turns the same MCP check from a log into a
fence: a shadow-blocked read returns `Memory key '<key>' is fenced by the
memory scope guard (<reason>).` and never returns the content. It still
requires `UC_MIXUA_SCOPE_GUARD` and the explicit `UC_MEMORY_*` context; without
that context the read is unchanged. The shadow log is emitted either way, so
the enforcement rate can be compared with the preceding stage. This is the
enforcement point for the MCP read path only; the OMP and Rust recall paths
remain unwired and #129 therefore stays `needs-contract`.

## Open decisions (need an owner before implementation)

1. **Identity source** - phase 2 uses explicit `UC_MEMORY_USER_ID` /
   `UC_MEMORY_AGENT_ID`; whether a worker id, project owner, or another
   config should supply the defaults still needs an owner.
2. **Risk source** - phase 2 uses explicit `UC_MEMORY_RISK`; injecting the
   per-attempt routed risk (`_model_router.route_subtask`) into the MCP server
   is still open.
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
