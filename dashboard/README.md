# UltimateAgents Dashboard

The browser UI has two routes: `/` for the product overview and
`#/dashboard` (also `/dashboard`) for live task, worker, event, scheduler,
search, file, metrics, and realtime-decision views. Most views use the Rust
Gateway through gRPC-Web; the Dashboard API provides REST and SSE snapshots as
a fallback.

The old browser OMP terminal (`#/tui`) and its `/ws/tui` PTY bridge have been
removed. Native OMP remains available separately through `run-omp.sh` and the
`packages/uc-orchestrator` extension.

## Runtime flow

```text
Browser overview `/` → gRPC-Web → Gateway :50051
Operations dashboard `#/dashboard`
  ├─ Task / Worker / Event / Scheduler panels → Gateway DashboardService
  ├─ Search / File / Repository panels → Gateway EngineService
  ├─ Realtime decision studio `#/dashboard/realtime` (shortcut R)
  │    ├─ live probes → Dashboard API → Gateway media :50052 + Valen :8088
  │    ├─ typed instruction + screenshot → POST /dashboard/api/realtime/decide
  │    └─ frame-linked computer.commands + gated fallback labels
  └─ REST / SSE fallback → Dashboard API :8080
```

## Product overview and screenshot tour

![UltimateAgents product home with the real screenshot tour](../docs/screenshots/product-overview-tour.png)

The `/` product page was refreshed with a tighter editorial rhythm and a
real-screenshot tour directly below the hero and metrics:

- `home-showcase` (**Product tour**) renders every capture from
  `src/lib/productShowcase.ts`: realtime click decision, guarded fallback,
  operator login, login-error feedback, and the command-center overview.
  Assets live under `public/showcase/` as optimized WebP files plus 560px rail
  thumbnails.
- The large stage and the **All screens** rail stay in sync. Every screenshot
  is visible in the rail; arrows and rail selection switch the active screen.
  Clicking the stage opens a lightbox rendered through a body portal so it
  covers the full viewport. `←`/`→` navigate, `Esc` closes, `Tab` is trapped
  inside the dialog, and focus returns to the stage button.
- The product page is fully bilingual: Chinese is the default and the top-bar
  `中文 / EN` switch swaps every section, screenshot tag/caption, runtime and
  replay state, CTA and error/empty state. The choice is stored under
  `uc_product_language` in `localStorage`, survives reloads, and updates
  `document.title` plus `document.documentElement.lang`. Copy lives in
  `src/lib/productPageCopy.ts` (page sections + tour controls),
  `src/lib/productShowcase.ts` / the copy bundle (all five captures in both
  languages), and the language-aware helpers in `src/lib/homeRuntime.ts`.
  Chinese uses a CJK UI font stack; English restores the editorial Georgia
  serif for display headings. Technical identifiers (WebRTC, gRPC-Web,
  TaskService, `computer.label`, etc.) remain in Latin script in both modes.
- **Readability polish**: the shell widens to 1240px and the desktop tour rail
  to 372px so copy can breathe. The type floor was lifted across the page:
  captions and metadata are at least 11–12px, supporting copy 13.5–15px,
  action buttons 14px (46px tall), and the tour title/copy/rail controls use
  larger sizes and spacing. Card minimum heights, the system map, workflow
  strip, replay timeline and CTA were re-proportioned to match; below 1040px
  the hero stacks, and the same readability rules are restated down to
  phone widths.
- All five product-tour screenshots (click decision, guarded fallback,
  operator sign-in, sign-in error and command-center overview) plus their
  thumbnails and documentation PNGs were recaptured from the rebranded
  running interfaces, replacing the pre-rebrand captures.
- At `≤1120px` the rail becomes a horizontally scrollable thumbnail strip; at
  `≤700px` hero, cards, workflow, system map, scenarios, and CTA stack into a
  single column. Motion respects `prefers-reduced-motion`.
- **Finishing polish**: the brand mark now reads `UA` (matching UltimateAgents)
  in the product header and sign-in screen; the `中文 / EN` switch is pinned
  outside the scrollable nav links so it stays visible on tablet and phone;
  section headings use balanced wrapping, leading copy uses pretty wrapping,
  the last 11px labels were nudged up, and the footer gained a localised
  **Back to top** anchor. Sign-in gallery captures were regenerated with the
  new `UA` mark.
- Supporting CSS lives in `src/styles/productTour.css` and
  `src/styles/homeRedesign.css` (loaded with the product route), keeping the
  shared operations-shell styles isolated.

## Operations dashboard polish

`src/styles/dashboardPolish.css` (loaded with `TerminalDashboard`) lifts the
operations shell out of its original 7–10px micro type while preserving the
terminal/command-center aesthetic:

- **Header**: 60px tall, a `UA` brand mark beside `ULTIMATE AGENTS`, 12.5px
  view tabs with a clear active pill, and tab overflow that scrolls cleanly
  instead of crushing labels on narrower laptops; redundant per-tab metadata
  and the tagline are removed to make room.
- **Command-center overview**: the board grows to a 1320px maximum with a
  wider 300px advisor column, larger cards (17–18px titles, 12px metadata),
  readable dispatch bars and swarm/empty states, a clearer session log, and
  the whole overview fits within the 1600×1000 viewport (706px board in a
  731px viewport).
- **Shared chrome**: panel headings 15px, command rail 11–12.5px labels,
  status pills and notice 11.5–12px, command bar 13.5px, keybar 11px, and a
  consistent `UA` mark. The layer uses the existing terminal colour variables,
  so both dark and light themes keep their own surfaces and contrast.
- **Tasks & Workers**: the task composer becomes a clean two-track grid
  (`138px` kind/project column + flexible description/action column) with
  40px controls, a 19px panel title and a matching history card; at desktop
  widths below `1340px` the composer and history stack in one main column.
  The Workers card uses the same radius/surface, a 19px title and a larger
  17px empty-state heading with readable supporting copy. Stale pills no
  longer overlap panel titles.
- **Realtime studio**: `src/styles/realtime.css` micro labels were lifted
  from 7–10px to 11–12px throughout the telemetry, decision workbench and
  gated-path cards; the hero tagline, badges, action buttons and command rows
  stay legible in dark/light themes and stack cleanly on a 390px phone.
- **Search & Logs**: rounded 12px panels with a 19px title and coloured
  status/count; a 40px search query field, 38px log search and 34px mode /
  limit chips (previously 9–10px labels in 20–28px controls); resizable
  result rows/snippets at 11.5–13px and a centred dashed empty state for
  event streams. Search filters wrap naturally and the 1280px layout keeps
  every control usable.
- **Memory & Inference**: the memory composer becomes a 12px-labelled form
  with 42px inputs, a 92px textarea and 38px actions; its default four-column
  grid switches to two columns below `1340px`. Inference uses 28px stat pills,
  30px action chips, 36px recovery inputs, 11–13px table text and dashed
  resource/experiment empty panels instead of bare 8–9px lines.
- **Governance & Effect receipts**: Attention, Approvals and Effect receipts
  share the same 12px-radius surface, 22–24px padding and 19px card title as
  the other views; Tailwind 10–11px micro labels are raised to 12–12.5px,
  and `text-xs` supporting copy to 13px. Restricted/offline states remain
  explicit (Offline badge, "unavailable" wording) instead of looking empty.
- **Dark / light switch, dark by default**: the topbar carries an explicit
  two-option `☾ 暗色 / ☀ 亮色` segmented control (`aria-pressed` state, visible
  on desktop, tablet and phone; compact at `≤360px`). A first visit always
  starts in dark mode regardless of the operating system's
  `prefers-color-scheme`; only an explicit choice switches the theme and is
  persisted under `uc_dashboard_theme`. The preference is applied before
  React renders (no flash), survives reloads, and storage failures fall back
  to dark. Light-mode offline branding stays amber instead of painting the
  online gradient behind non-transparent text.
- **Tablet + phone readability**: a dedicated `≤1100px` layer brings the same
  rounded cards and readable type to compact layouts without changing their
  grid rows or bottom navigation: overview cards get 17px titles and
  `12px` advisor text, panel headers 15px, Tasks a two-track 40px-control form
  (stale pills stay clear of titles), Workers a larger empty state, Logs a
  centred dashed empty stream, Search 38px query / 30px chips, Memory 40px
  inputs with wrapped actions, Inference 26px stat pills and dashed empty
  panels, and governance/effect cards 12–12.5px text. The shell gains larger
  mobile action buttons (`11px`, 28px high), 9px/8.5px bottom-nav labels with
  15–16px icons, 32px command input, readable live pills and a wrapping
  notice. Tablet-only rules also raise connection labels to 10.5px and the
  persistent command rail to 10.5–12px. `≤360px` keeps the compact theme
  switch and brand sizes.
- The desktop visuals remain scoped to `≥1101px`; tablet and phone keep their
  existing compact grid rows, touch navigation and bottom-bar layout.

![Optimized command center in the dark theme](../docs/screenshots/dashboard-overview.png)

![Optimized command center in the light theme](../docs/screenshots/dashboard-overview-light.png)

![Polished Tasks view with readable composer and history card](../docs/screenshots/dashboard-tasks.png)

![Polished Workers view with a larger empty state](../docs/screenshots/dashboard-workers.png)

![Realtime decision studio after its typography pass](../docs/screenshots/dashboard-realtime.png)

![Polished Search view with larger query controls and filter chips](../docs/screenshots/dashboard-search.png)

![Polished Memory view with a readable layered-memory composer](../docs/screenshots/dashboard-memory.png)

![Logs view with a centred empty state and readable stream header](../docs/screenshots/dashboard-logs.png)

![Inference experiments view with stat pills and dashed empty panels](../docs/screenshots/dashboard-inference.png)

![Optimized phone-sized command center in the dark theme](../docs/screenshots/dashboard-mobile.png)

![Optimized phone-sized command center in the light theme](../docs/screenshots/dashboard-mobile-light.png)

## Realtime decision studio

![Realtime decision studio showing a tested click decision](../docs/screenshots/realtime-decision-studio.png)

![Guarded label fallback for a low-confidence target](../docs/screenshots/realtime-decision-studio-guard.png)

Open `#/dashboard/realtime`, press `R` in the dashboard, or use the
**Realtime decision studio** card on the product overview. The studio is an
operator surface for the full-duplex media gateway and the local
Valen-CUA-Preview decision service:

- **Telemetry** reports Gateway media reachability/session capacity, model
  load state, 4-bit footprint, and the active safety thresholds from live
  `/dashboard/api/realtime/overview` probes (polled every 8 seconds).
- **Decision workbench** bundles a synthetic Settings demo frame and accepts
  PNG/JPEG/WebP uploads up to 8 MiB. Choose a Chinese or English preset, edit
  the typed instruction, and run one real model decision. The bounding box,
  click point, intent / grounding confidence, latency and allowlisted command
  chain are drawn from the service response; `Ctrl+Enter` submits.
- **Guard states** are explicit: low-confidence grounding or non-actionable
  intent renders an amber `computer.label` result, never a click. Offline
  services show their endpoint and startup command instead of sample data.
- **Sessions and history** list active Gateway sessions from
  `GET /realtime/sessions` and keep the last six decisions in page memory.

The browser talks only to same-origin Dashboard API routes implemented in
`python/ultimate_agents/dashboard/realtime_api.py`:

| Route | Purpose |
|-------|---------|
| `GET /dashboard/api/realtime/overview` | Concurrent Gateway `/realtime/health` + Valen `/health` projections |
| `GET /dashboard/api/realtime/sessions` | Active Gateway session snapshots (forwards bearer auth) |
| `POST /dashboard/api/realtime/decide` | Validates instruction/image and proxies one `/v1/decide` call |

They use the dashboard's normal auth check. Service locations can be overridden
with `UC_MEDIA_GATEWAY_URL` (default `http://127.0.0.1:50052`) and
`UC_MEDIA_DECISION_SERVICE_URL` or `UC_MEDIA_DECISION_URL` (default
`http://127.0.0.1:8088`). The studio never fabricates a live decision: if the
model is offline the run button is disabled and the probe error is shown.

## Local commands

```bash
pnpm install
pnpm run dev
pnpm run build
pnpm run lint
pnpm run test
```

Vite serves `http://127.0.0.1:5173/` and proxies gRPC-Web requests to
`127.0.0.1:50051` and Dashboard REST/SSE requests to `127.0.0.1:8080`.
Production preview: `https://agents.jameryw.dev/` (the legacy `uc.jameryw.dev`
host returns a 308 redirect to the canonical domain).

## Operator login

![UltimateAgents operator login: username and password](../docs/screenshots/dashboard-login.png)

![Login rejected with a generic username-or-password error](../docs/screenshots/dashboard-login-error.png)

The dashboard opens on a username/password sign-in screen when authentication
is configured. The form posts `{username, password}` to
`POST /dashboard/api/auth/login`; credentials are verified by the Dashboard API
(constant-time, with the same generic error for a bad username or password).

Environment:

| Variable | Meaning |
| --- | --- |
| `DASHBOARD_USERNAME` | Operator username (default `admin`; `UC_DASHBOARD_USERNAME` is also accepted). |
| `DASHBOARD_PASSWORD` | Operator password. When empty it falls back to `UC_DASHBOARD_TOKEN`. Also remains a legacy static Dashboard bearer secret. |
| `UC_DASHBOARD_TOKEN` | Shared Gateway bearer. Returned to the browser as `gateway_access_token` only after successful login. |
| `DASHBOARD_SESSION_TTL_SECONDS` | Signed-session lifetime, default 43200 (12 h), clamped 300–604800. |
| `DASHBOARD_SESSION_SECRET` | Optional dedicated HMAC signing key; defaults to the login password. |

**Default login:** the username defaults to `admin`. There is no hard-coded
password in the repository: the password is `DASHBOARD_PASSWORD` when set and
otherwise falls back to the deployment's `UC_DASHBOARD_TOKEN`; when neither is
configured the login gate stays closed. The local preview instance uses its
own `DASHBOARD_PASSWORD` (not a production default); the production deployment
continues to use its existing `UC_DASHBOARD_TOKEN` as the password.

Successful login returns:

- `access_token`: a short-lived `ucs1.<payload>.<signature>` HMAC-SHA256
  session for Dashboard REST/SSE routes (no password in the payload).
- `gateway_access_token`: the shared Gateway bearer (or `null` when the Gateway
  is open), attached only to gRPC-Web calls.

The browser stores them separately as `uc_dashboard_token` and
`uc_gateway_token`; legacy single-token sessions still fall back to the old
behavior. `GET /dashboard/api/auth/status` returns `{auth_required,
authenticated}` for initial loading, and logout clears both values. Rotating
the username, password, or signing secret invalidates existing sessions.
