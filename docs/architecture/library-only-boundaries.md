# Library-only architecture boundaries

This inventory records the remaining `library only` rows after the V11–V29
wiring passes. Each row implements a deterministic policy/state library in
uc-engine or the orchestrator, but has no real in-repo caller because the data
or runtime it consumes is owned by an external system. None of these is an
unfinished adapter to an existing in-repo feed.

| Period | Area | External boundary required for a live caller |
| --- | --- | --- |
| V11 | Out-of-order speculative execution | An execution backend must emit speculative read traces / TraceIr observations; no engine path currently produces them. |
| V12 | Soei evidence ledger | A multi-agent evidence exchange must produce ProvEdge records; the gateway/worker has no producer. |
| V13 | AsynCodeBench dependency checker | An async-API benchmark harness must supply symbol probes and expected dependency signatures. |
| V14 | HerAgent setup blocks | A setup-block driver must supply observed block execution results; no environment setup loop exists. |
| V14 | CrossSWE contract propagation | The orchestrator has no cross-repository change-contract graph to propagate. |
| V15 | SWE-Gate verifier | An independent reviewer or sandbox must supply constraint observations and reward-hack flags; the verifier never runs tests itself. |
| V15 | OS-Bench migration gate | A cross-OS benchmark runner must supply migration evidence. |
| V16 | TokenCast budgeter | An execution planner must supply future segment reread forecasts; the worker only has realized token usage. |
| V16 | Expert rubric calibrator | An expert-authored rubric control suite (reference, unmodified, inert, alternative, adversarial) must be supplied externally. |
| V19 | Argus + PMG runtime | An RL/engine loop must supply runtime strategy state and physical constraints. |
| V20 | Harness awareness routing | Verified multi-endpoint tool-health telemetry must exist; the local MCP surface has no endpoint pool to route over. |
| V20 | MemSidecar scheduling | A memory retrieval sidecar must supply hook events, verified weight records, and prefetch predictions. |
| V21 | Continuous benchmark calibration | A benchmark runner must supply sequential calibration samples; no runner is present. |
| V22 | Monitor firewall | A supervision/escalation channel must supply the monitored events. |
| V23 | Sandbox residency virtualisation | A node scheduler must supply residency limits, eviction pressure, and tenants. |
| V23 | MCP germline isolation | An OS/process-isolated MCP execution broker must execute the returned fork plans; the Python MCP server calls in-process handlers. |
| V23 | Causal privilege minimisation | An authorisation server or capability-token store must issue and verify tokens; none is wired into the gateway or MCP path. |
| V23 | Metal command scheduling | An Apple Silicon node registry and cross-node execution transport are absent. |
| V25 | Safe Rust binding wavefront | A bindgen/rustc/Miri binding-generation pipeline must supply the wave plan inputs. |
| V26 | Cross-source compositional-harm guard | A broker must collect screen, tool-output, file, and instruction observations plus an external harm-pattern policy; the MCP call sees only one tool invocation. |
| V26 | Pooled prover and curiosity | Installed external provers (for example Isabelle, Lean, Miri) and verification jobs must supply scores and outcomes. |
| V27 | Token heat telemetry | A per-tool-call git tree delta and token-count feed must exist; the worker only records the final attempt diff. |
| V28 | Prefix-cache metastability budget | A live inference-server session feed must supply resident KV demand, priorities, and shared-prefix sizes. |
| V29 | Weakest-subagent safety barrier | A subagent delegation runtime must supply model family, risk tier, and raw evidence payloads; the Python worker does not delegate. |

The adapters that do have real in-repo feeds were wired behind explicit opt-in
flags or commands before this boundary record. These rows stay `library only`
rather than receiving synthetic input; a future integration should attach the
named external feed and then remove the corresponding triage decision.
