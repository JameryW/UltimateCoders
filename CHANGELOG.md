# Changelog

## [Unreleased]

### Added

- Gateway realtime media module (`uc-media`): Skydive-shaped full-duplex WebRTC sessions carrying Opus audio, H.264 video with STIME frame timing, and an ordered JSON data channel; `POST /realtime/sd` signaling, instruction receipts, frame-linked command streams, safety gating, bearer auth/CORS, bounded session slots, and loopback/pluggable `CommandAgent` backends.
- Integrated `Valen-Team/Valen-CUA-Preview` (pinned `44124ee8`) decision model: local Python HTTP service with 4-bit NF4 loading for 8 GB GPUs (~3.1 GiB VRAM), H.264 GOP decoding, bilingual click grounding and safe label fallbacks; Rust `HttpDecisionAgent` bridges instructions + IDR/SPS/PPS GOPs to `/v1/decide` and injects allowlisted frame-linked commands asynchronously through `SessionCore`; `scripts/run-decision-service.ps1` launcher; policy/service/live tests.
- Dashboard realtime decision studio (`#/dashboard/realtime`, shortcut `R`) and matching product-overview capability card: live Gateway/Valen telemetry, synthetic demo frame + upload staging, bounding-box/click-point overlay, Chinese/English prompt presets, guarded `computer.label` states, recent-decision history and WebRTC session monitor; same-origin Dashboard API bridge (`/dashboard/api/realtime/overview`, `/sessions`, `/decide`) with auth and validation, plus authenticated Gateway `GET /realtime/sessions` list.
- Dashboard username/password sign-in: new full-viewport login screen with username, password visibility toggle and error/loading states; `POST /dashboard/api/auth/login`, `GET /dashboard/api/auth/status`, HMAC-signed expiring sessions, separate REST-session and Gateway-bearer storage, legacy static-bearer compatibility, and `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD` / session TTL configuration.
- Product overview refresh with an interactive real-screenshot tour: all five real captures (realtime click, guarded fallback, operator login, login-error feedback, command-center overview) are staged with a synchronized rail, arrow navigation, portal lightbox with keyboard/focus handling, responsive horizontal rail, optimized WebP assets and derived counts; tighter hero, four-across agent modes, framed system map/workflow, consistent cards/hover effects and improved mobile rhythm.
- Public deployment domain migrated from `uc.jameryw.dev` to `agents.jameryw.dev`: AliDNS A record points at the existing edge proxy, the wildcard `*.jameryw.dev` certificate covers TLS, both proxy and origin nginx serve the canonical `agents` Host, and `uc.jameryw.dev` now returns a 308 method-preserving redirect (path/query preserved).
- Product overview copy unified in Chinese: localized navigation, hero, section headings, all five screenshot-tour tags/captions, runtime and replay status labels, workflow, scenarios and CTAs; Chinese-first heading/UI typography and `lang="zh-CN"` while the product page is mounted; tests guard against untranslated page copy. Technical product names and identifiers (UltimateAgents, WebRTC, gRPC-Web, TaskService, H.264, etc.) remain unchanged.
- Full product rebrand to **UltimateAgents**: Python package, distribution and import path (`ultimate_agents`), CLI module names, generated TypeScript message symbols, docs, skills and architecture SVG assets now use the new brand; split-logo UI strings updated in the header, login screen and terminal dashboard. The protobuf wire namespace remains `ultimate_coders` (and the proxy location `/ultimate_coders.`) so the updated dashboard stays compatible with the already deployed Rust gateway.
- Production deployment at `https://agents.jameryw.dev/`: new frontend image `localhost/uc-dashboard:agents-20261226` (Chinese product page, real screenshot tour, rebrand, username/password login) and backend image `localhost/uc-api-agents:20261226` (renamed `ultimate_agents.dashboard`, login/session API, event replay and realtime bridge); previous `uc-ui`/`uc-api` containers retained as stopped `*-rollback-20261226` rollback targets.
- Bilingual product overview (`中文 / EN`): a persistent top-bar language switch swaps all product-page copy, screenshot-tour captions and controls, runtime/replay states, document title and `lang`, with Chinese-first sans display type and restored English editorial serif; default remains Chinese and the choice persists in `localStorage` under `uc_product_language`. Also documents the default login rule (`admin`; `DASHBOARD_PASSWORD` or fallback `UC_DASHBOARD_TOKEN`; no hard-coded password).
- Product overview readability & layout polish + fresh screenshots: widened shell (1240px) and tour rail (372px), raised smallest type from 7–10px to a practical reading scale (labels 11.5–12px, supporting copy 13.5–15px, buttons 14px/46px high), re-proportioned cards, realtime flow, system map, workflow, replay and CTA, hero stacks below 1040px and the tour rail becomes horizontal at ≤1120px; all five gallery captures, thumbnails and documentation PNGs regenerated from the rebranded UI (local live realtime click/guard decisions with Valen, updated login/error screens, production command center).
- Product overview finishing polish: `UA` brand mark replaces leftover `UC` initials in the header and sign-in screen; the `中文 / EN` switcher is pinned outside the horizontally scrolling navigation so it is always visible on tablet and phone; balanced heading/pretty paragraph wrapping, final micro-label bumps and a localised footer **Back to top** link; login/error gallery captures and documentation images refreshed with the `UA` mark.

## [0.2.1] - 2026-08-11

### Added

- Shared UC command parsing and execution for Dashboard and TUI task actions.
- TUI command bar for submitting, inspecting, pausing, resuming, and cancelling tasks through the real backend.

### Fixed

- Hardened dashboard gRPC-Web and TUI WebSocket proxying for long-lived streams.
- Improved worker runtime dependency coverage for Claude Code and Codex execution.
- Kept task submission and task-control feedback connected to the real TaskService path instead of demo-only state.
