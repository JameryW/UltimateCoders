import { useCallback, useEffect, useRef, useState } from "react";
import { getStoredToken } from "@/hooks/useAuth";
import { useGrpcWeb } from "@/hooks/useGrpcWeb";
import { AGENT_MODES } from "@/lib/agentKinds";
import {
  PRODUCT_PAGE_COPY,
  persistProductLanguage,
  readStoredProductLanguage,
  systemMapLayerCount,
  systemMapSentence,
  type ProductLanguage,
} from "@/lib/productPageCopy";
import { PRODUCT_SCREENSHOTS } from "@/lib/productShowcase";
import { ProductTour } from "@/components/home/ProductTour";
import "../styles/homeRedesign.css";
import {
  cleanReplaySummary,
  fetchWorkflowReplays,
  formatReplayDuration,
  WorkflowReplayRequestError,
  type WorkflowReplayRun,
} from "@/lib/replays";
import {
  DASHBOARD_HREF,
  RUNTIME_POLL_INTERVAL_MS,
  RUNTIME_PROBE_TIMEOUT_MS,
  formatSyncAge,
  homeDocumentTitle,
  nextPollDelay,
  padOrdinal,
  pollingActive,
  probeGateway,
  runtimeBadge,
  runtimeStatusLabel,
  showcaseMetrics,
  showcasePrimaryCta,
  showcaseRuntimeMode,
  transportLabel,
  type ProbeState,
} from "@/lib/homeRuntime";

const SHOWCASE_HREF = "#home-showcase";

const NAV_SECTION_IDS = [
  "home-overview",
  "home-showcase",
  "home-agent-modes",
  "home-capabilities",
  "home-workflow",
  "home-replay",
  "home-scenarios",
] as const;

function gatewayStatusLabel(status: string, language: ProductLanguage): string {
  const labels = PRODUCT_PAGE_COPY[language].runtime.gatewayStatus as Record<string, string>;
  return labels[status.toLowerCase()] ?? status;
}

function replayStatusLabel(status: string, language: ProductLanguage): string {
  const labels = PRODUCT_PAGE_COPY[language].replay.status as Record<string, string>;
  return labels[status.toLowerCase()] ?? PRODUCT_PAGE_COPY[language].replay.statusFallback;
}

type ReplayState = "idle" | "loading" | "ready" | "empty" | "auth" | "error";

function shortReplayId(value: string): string {
  if (value.length <= 18) return value;
  return `${value.slice(0, 9)}…${value.slice(-6)}`;
}

function replayAge(updatedAt: string | null, nowMs: number, language: ProductLanguage): string {
  if (!updatedAt) return PRODUCT_PAGE_COPY[language].replay.noTimestamp;
  const parsed = Date.parse(updatedAt);
  if (!Number.isFinite(parsed)) return PRODUCT_PAGE_COPY[language].replay.noTimestamp;
  return formatSyncAge(parsed, nowMs, language);
}

type RuntimeSnapshot = {
  gatewayStatus: string;
  gatewayVersion: string;
  taskTotal: number | null;
  lastSyncedAt: number | null;
};

const initialRuntime: RuntimeSnapshot = {
  gatewayStatus: "waiting",
  gatewayVersion: "—",
  taskTotal: null,
  lastSyncedAt: null,
};

export default function HomePage() {
  const [language, setLanguage] = useState<ProductLanguage>(() => readStoredProductLanguage());
  const copy = PRODUCT_PAGE_COPY[language];
  const navSections = copy.navLabels.map((label, index) => ({ id: NAV_SECTION_IDS[index]!, label }));
  const workflow = copy.workflow.items;
  const systemLayers = copy.systemMap.layers;
  const capabilities = copy.capabilities.cards;
  const scenarios = copy.scenarios.items;
  const agentModeCopy = copy.agentModes.cards as Record<string, { title: string; signal: string; detail: string }>;
  const localizedAgentModes = AGENT_MODES.map((mode) => ({
    ...mode,
    ...(agentModeCopy[mode.kind] ?? { title: mode.title, signal: mode.signal, detail: mode.detail }),
  }));
  const [probe, setProbe] = useState<ProbeState>("probing");
  const [probeNonce, setProbeNonce] = useState(0);
  const probeAbortRef = useRef<AbortController | null>(null);
  // Only talk to the Gateway once a probe proved there is one behind this host:
  // the showcase is also published as a purely static page.
  const { connectionState, healthCheck, listTasks } = useGrpcWeb({
    enabled: probe === "reachable",
  });

  const [runtime, setRuntime] = useState<RuntimeSnapshot>(initialRuntime);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [consecutiveFailures, setConsecutiveFailures] = useState(0);
  const failuresRef = useRef(0);
  const [activeSection, setActiveSection] = useState<string>(NAV_SECTION_IDS[0]);
  const [replays, setReplays] = useState<WorkflowReplayRun[]>([]);
  const [replayState, setReplayState] = useState<ReplayState>("idle");
  const [activeReplayId, setActiveReplayId] = useState<string | null>(null);
  const [replayCursor, setReplayCursor] = useState(0);
  const [replayPlaying, setReplayPlaying] = useState(false);
  const replayAbortRef = useRef<AbortController | null>(null);
  const previousDocumentRef = useRef<{ title: string; lang: string } | null>(null);

  const mode = showcaseRuntimeMode({
    probe,
    connected: connectionState === "connected",
    consecutiveFailures,
  });
  const badge = runtimeBadge(mode, language);
  const isLive = mode === "live";
  const statusLabel = isLive ? transportLabel(connectionState, language) : runtimeStatusLabel(mode, language);
  const canRefresh = probe === "reachable";

  // Only a host that answered the probe may be advertised as a dashboard; on a
  // static showcase the primary action opens the execution loop and explains why.
  const primaryCta = showcasePrimaryCta(mode, language);
  const primaryIsDashboard = primaryCta.href === DASHBOARD_HREF;
  const primaryArrow = primaryIsDashboard ? "→" : "↓";
  const secondaryCta = primaryIsDashboard
    ? { label: copy.hero.secondaryShowcase, href: SHOWCASE_HREF, arrow: "↓" }
    : { label: copy.hero.secondaryDashboard, href: DASHBOARD_HREF, arrow: "→" };

  const refreshRuntime = useCallback(async (): Promise<boolean> => {
    setIsRefreshing(true);
    const [health, tasks] = await Promise.allSettled([healthCheck(), listTasks()]);
    setIsRefreshing(false);
    if (health.status !== "fulfilled") {
      failuresRef.current += 1;
      setConsecutiveFailures(failuresRef.current);
      return false;
    }
    failuresRef.current = 0;
    setConsecutiveFailures(0);
    const syncedAt = Date.now();
    setNowMs(syncedAt);
    setRuntime((current) => ({
      gatewayStatus: (health.value.status || "healthy").toLowerCase(),
      gatewayVersion: health.value.version || "—",
      taskTotal: tasks.status === "fulfilled" ? tasks.value.total : current.taskTotal,
      lastSyncedAt: syncedAt,
    }));
    return true;
  }, [healthCheck, listTasks]);

  const loadReplays = useCallback(async (signal?: AbortSignal): Promise<void> => {
    setReplayState("loading");
    try {
      const runs = await fetchWorkflowReplays(fetch, getStoredToken(), signal);
      if (signal?.aborted) return;
      setReplays(runs);
      setReplayState(runs.length > 0 ? "ready" : "empty");
      setActiveReplayId((current) =>
        current && runs.some((run) => run.id === current) ? current : runs[0]?.id ?? null,
      );
      setReplayCursor(0);
      setReplayPlaying(false);
    } catch (error) {
      if (signal?.aborted || (error instanceof DOMException && error.name === "AbortError")) {
        return;
      }
      if (error instanceof WorkflowReplayRequestError && (error.status === 401 || error.status === 403)) {
        setReplays([]);
        setReplayState("auth");
        setReplayPlaying(false);
        return;
      }
      setReplays([]);
      setReplayState("error");
      setReplayPlaying(false);
    }
  }, [setReplayCursor, setReplayPlaying]);

  useEffect(() => {
    // Replay is a REST read with the same token as the rest of the dashboard.
    // It must not wait for the gRPC probe: on a deployed dashboard the health
    // probe itself is auth-gated, so a probe-gated fetch would show "offline"
    // to an anonymous visitor instead of the sign-in prompt that unblocks them.
    const controller = new AbortController();
    replayAbortRef.current = controller;
    // Defer the first fetch by a microtask: `loadReplays` flips the state to
    // "loading" synchronously, and a state update in the effect body would
    // cascade a render before the fetch even starts.
    queueMicrotask(() => {
      if (!controller.signal.aborted) void loadReplays(controller.signal);
    });
    return () => {
      controller.abort();
      if (replayAbortRef.current === controller) replayAbortRef.current = null;
    };
  }, [loadReplays]);

  const activeReplay = replays.find((run) => run.id === activeReplayId) ?? replays[0] ?? null;
  const replaySteps = activeReplay?.steps ?? [];
  const hasReplayRuns = replays.length > 0;
  const canRefreshReplay = replayState !== "loading";
  const replaySourceLabel =
    replayState === "auth"
      ? copy.replay.sourceAuth
      : replayState === "loading" && !hasReplayRuns
        ? copy.replay.sourceLoading
        : hasReplayRuns || replayState === "empty"
          ? copy.replay.sourceLive
          : replayState === "error" && probe === "reachable"
            ? copy.replay.sourceFailed
            : probe !== "reachable"
              ? copy.replay.sourceOffline
              : copy.replay.sourceLive;
  const replaySourceClass =
    replayState === "auth"
      ? "home-replay-source-auth"
      : hasReplayRuns || replayState === "empty"
        ? "home-replay-source-live"
        : "";
  const replayCursorIndex = replaySteps.length > 0
    ? Math.min(replayCursor, replaySteps.length - 1)
    : 0;
  const currentReplayStep = replaySteps[replayCursorIndex] ?? null;
  const currentReplaySummary = cleanReplaySummary(currentReplayStep?.summary);

  useEffect(() => {
    if (!replayPlaying || !activeReplay || replaySteps.length === 0) return;
    const timer = window.setTimeout(() => {
      if (replayCursor >= replaySteps.length - 1) {
        setReplayPlaying(false);
        return;
      }
      setReplayCursor(replayCursor + 1);
    }, 1_200);
    return () => window.clearTimeout(timer);
  }, [activeReplay, replayCursor, replayPlaying, replaySteps.length]);

  const selectReplay = useCallback((run: WorkflowReplayRun) => {
    setActiveReplayId(run.id);
    setReplayCursor(0);
    setReplayPlaying(false);
  }, [setReplayCursor, setReplayPlaying]);

  const toggleReplay = useCallback(() => {
    if (!activeReplay) return;
    if (replayPlaying) {
      setReplayPlaying(false);
      return;
    }
    if (replayCursor >= replaySteps.length - 1) setReplayCursor(0);
    setReplayPlaying(true);
  }, [activeReplay, replayCursor, replayPlaying, replaySteps.length, setReplayCursor, setReplayPlaying]);

  const handleReplayRefresh = useCallback(() => {
    replayAbortRef.current?.abort();
    const controller = new AbortController();
    replayAbortRef.current = controller;
    void loadReplays(controller.signal);
  }, [loadReplays]);

  const probeOnce = useCallback(async (): Promise<ProbeState> => {
    probeAbortRef.current?.abort();
    const controller = new AbortController();
    probeAbortRef.current = controller;
    const timer = window.setTimeout(() => controller.abort(), RUNTIME_PROBE_TIMEOUT_MS);
    try {
      return await probeGateway(fetch, controller.signal, getStoredToken());
    } finally {
      window.clearTimeout(timer);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    void probeOnce().then((verdict) => {
      if (cancelled) return;
      setProbe(verdict);
      // useGrpcWeb's lifecycle effect opens the stream when enabled flips true.
    });
    return () => {
      cancelled = true;
      probeAbortRef.current?.abort();
    };
  }, [probeOnce, probeNonce]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 5_000);
    return () => window.clearInterval(timer);
  }, []);

  // Poll only while the card claims a live or connecting transport. Keying the
  // loop on the mode is what makes it stop when the card says OFFLINE — and what
  // makes it restart by itself when a manual retry brings the Gateway back.
  useEffect(() => {
    if (!pollingActive(mode)) return;
    let cancelled = false;
    let timer: number | undefined;
    const tick = async () => {
      const ok = await refreshRuntime();
      if (cancelled) return;
      // Back off on failure instead of retrying every 30s forever; the mode
      // turns "stalled" once the budget is spent and the cleanup cancel wins.
      timer = window.setTimeout(
        () => void tick(),
        ok ? RUNTIME_POLL_INTERVAL_MS : nextPollDelay(failuresRef.current),
      );
    };
    timer = window.setTimeout(() => void tick(), 0);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [mode, refreshRuntime]);

  // Keep the document title, language attribute and heading typography in sync
  // with the selected copy language while the product overview is mounted.
  useEffect(() => {
    if (previousDocumentRef.current === null) {
      previousDocumentRef.current = { title: document.title, lang: document.documentElement.lang };
    }
    document.title = homeDocumentTitle(language);
    document.documentElement.lang = language === "en" ? "en" : "zh-CN";
  }, [language]);

  useEffect(
    () => () => {
      const previous = previousDocumentRef.current;
      if (previous === null) return;
      document.title = previous.title;
      document.documentElement.lang = previous.lang;
    },
    [],
  );

  // Scroll-spy: the sticky header highlights the section in view.
  useEffect(() => {
    if (typeof IntersectionObserver === "undefined") return;
    const tracked = NAV_SECTION_IDS
      .map((id) => document.getElementById(id))
      .filter((element): element is HTMLElement => element !== null);
    if (tracked.length === 0) return;
    const visible = new Set<string>();
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) visible.add(entry.target.id);
          else visible.delete(entry.target.id);
        }
        const first = tracked.find((element) => visible.has(element.id));
        setActiveSection(first ? first.id : NAV_SECTION_IDS[0]);
      },
      { rootMargin: "-96px 0px -55% 0px", threshold: 0 },
    );
    for (const element of tracked) observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const handleRefresh = useCallback(() => {
    if (canRefresh) {
      void refreshRuntime();
      return;
    }
    // Not reachable: re-probe rather than hammer a backend that is not there.
    setProbe("probing");
    setProbeNonce((nonce) => nonce + 1);
  }, [canRefresh, refreshRuntime]);

  const changeLanguage = (nextLanguage: ProductLanguage) => {
    setLanguage(nextLanguage);
    persistProductLanguage(nextLanguage);
  };

  return (
    <main className="home-page" data-language={language}>
      <div className="home-grid-glow" aria-hidden="true" />
      <a className="home-skip-link" href="#home-content">
        {copy.skipLink}
      </a>
      <header className="home-topbar">
        <div className="home-shell">
          <nav className="home-nav" aria-label={copy.navAria}>
            <a className="home-brand" href="#home-overview">
              <span className="home-brand-mark" aria-hidden="true">UA</span>
              <span>
                <strong>UltimateAgents</strong>
                <small>{copy.brandTagline}</small>
              </span>
            </a>
            <div className="home-nav-right">
              <div className="home-nav-links">
                {navSections.map((section) => (
                  <a
                    key={section.id}
                    className={`home-nav-link ${activeSection === section.id ? "home-nav-link-active" : ""}`}
                    href={`#${section.id}`}
                    aria-current={activeSection === section.id ? "true" : undefined}
                  >
                    {section.label}
                  </a>
                ))}
                <a className="home-nav-link" href="#/dashboard">
                  {copy.dashboardNav} <span aria-hidden="true">↗</span>
                </a>
              </div>
              <div className="home-language-switch" role="group" aria-label={copy.languageGroupAria}>
                {(["zh", "en"] as const).map((code) => (
                  <button
                    key={code}
                    type="button"
                    className={`home-language-option ${language === code ? "is-active" : ""}`}
                    aria-pressed={language === code}
                    lang={code === "zh" ? "zh-CN" : "en"}
                    onClick={() => changeLanguage(code)}
                  >
                    {code === "zh" ? copy.languageZh : copy.languageEn}
                  </button>
                ))}
              </div>
            </div>
          </nav>
        </div>
        <div className="home-scroll-progress" aria-hidden="true" />
      </header>

      <div className="home-shell" id="home-content" tabIndex={-1}>
        <section className="home-hero" id="home-overview" aria-labelledby="home-hero-title">
          <div className="home-hero-copy">
            <div className="home-eyebrow"><span className="home-eyebrow-dot" /> {copy.hero.eyebrow}</div>
            <h1 id="home-hero-title">{copy.hero.line1}<br /><em>{copy.hero.line2}</em></h1>
            <p className="home-hero-lede">{copy.hero.lede}</p>
            <div className="home-hero-actions">
              <a className="home-button home-button-primary" href={primaryCta.href}>
                {primaryCta.label} <span aria-hidden="true">{primaryArrow}</span>
              </a>
              <a className="home-button home-button-secondary" href={secondaryCta.href}>
                {secondaryCta.label} <span aria-hidden="true">{secondaryCta.arrow}</span>
              </a>
            </div>
            <div className="home-trust-line">
              <span>{copy.hero.trust1}</span>
              <span className="home-trust-divider" />
              <span>{copy.hero.trust2}</span>
            </div>
          </div>

          <div className="home-runtime-card" aria-label={copy.runtime.aria}>
            <div className="home-runtime-topline">
              <span className={`home-status-dot ${isLive ? "home-status-dot-live" : ""}`} />
              <span>{statusLabel}</span>
              <span className={`home-runtime-mode ${isLive ? "home-runtime-mode-live" : ""}`}>
                {badge}
              </span>
              <button className="home-refresh-button" type="button" onClick={handleRefresh} disabled={isRefreshing || probe === "probing"}>
                {isRefreshing ? copy.runtime.refreshSyncing : canRefresh && mode !== "stalled" ? copy.runtime.refresh : copy.runtime.retry}
              </button>
            </div>
            <div className="home-runtime-title">{copy.runtime.title}</div>
            <div className="home-runtime-address">gRPC-Web · WatchTask · TaskService</div>
            <div className="home-runtime-divider" />
            <div className="home-runtime-grid">
              <div>
                <span>{copy.runtime.gateway}</span>
                <strong className={runtime.gatewayStatus === "healthy" || runtime.gatewayStatus === "ok" ? "home-live-text" : ""}>
                  {gatewayStatusLabel(runtime.gatewayStatus, language)}
                </strong>
              </div>
              <div><span>{copy.runtime.version}</span><strong>{runtime.gatewayVersion}</strong></div>
              <div><span>{copy.runtime.tasks}</span><strong>{runtime.taskTotal ?? "—"}</strong></div>
              <div><span>{copy.runtime.eventStream}</span><strong className={isLive ? "home-live-text" : ""}>{isLive ? copy.runtime.watching : copy.runtime.standby}</strong></div>
            </div>
            {mode === "preview" ? (
              <p className="home-runtime-hint">{copy.runtime.previewHint}</p>
            ) : null}
            {mode === "stalled" ? (
              <p className="home-runtime-hint">{copy.runtime.stalledHint}</p>
            ) : null}
            <div className="home-runtime-foot">
              <span>{copy.runtime.snapshotPrefix}{formatSyncAge(runtime.lastSyncedAt, nowMs, language)}</span>
              <span>
                {mode === "stalled"
                  ? copy.runtime.pausedNote
                  : canRefresh
                    ? copy.runtime.autoRefreshNote
                    : copy.runtime.noApiNote}
              </span>
            </div>
          </div>
        </section>

        <div className="home-metrics" aria-label={copy.metricsAria}>
          {showcaseMetrics(workflow.length, language).map((metric) => (
            <div key={metric.label}><strong>{metric.value}</strong><span>{metric.label}</span></div>
          ))}
        </div>

        <section className="home-section home-showcase-section" id="home-showcase" aria-labelledby="showcase-title">
          <div className="home-section-heading home-section-heading-tight">
            <div>
              <div className="home-section-kicker">{copy.showcase.kicker}</div>
              <h2 id="showcase-title">{copy.showcase.line1}<br /><em>{copy.showcase.line2}</em></h2>
            </div>
            <div className="home-showcase-aside">
              <p>{copy.showcase.aside}</p>
              <div className="home-showcase-meta" aria-label={copy.showcase.metaAria}>
                <span>{PRODUCT_SCREENSHOTS.length}{copy.showcase.metaCountSuffix}</span>
                <span>{copy.showcase.metaReal}</span>
                <span>{copy.showcase.metaZoom}</span>
              </div>
            </div>
          </div>
          <ProductTour language={language} />
        </section>

        <section className="home-section" id="home-agent-modes" aria-labelledby="agent-modes-title">
          <div className="home-section-heading">
            <div>
              <div className="home-section-kicker">{copy.agentModes.kicker}</div>
              <h2 id="agent-modes-title">{copy.agentModes.line1}<br /><em>{copy.agentModes.line2}</em></h2>
            </div>
            <p>{copy.agentModes.paragraph}</p>
          </div>
          <div className="home-capability-grid home-agent-mode-grid">
            {localizedAgentModes.map((mode, position) => (
              <article className={`home-capability-card home-tone-${mode.tone}`} key={mode.kind}>
                <div className="home-card-topline"><span>{padOrdinal(position + 1)}</span><span className="home-card-signal">{mode.signal}</span></div>
                <h3>{mode.title}</h3>
                <p>{mode.detail}</p>
                <div className="home-card-line" />
              </article>
            ))}
          </div>
        </section>

        <section className="home-section" id="home-capabilities" aria-labelledby="capabilities-title">
          <div className="home-section-heading">
            <div>
              <div className="home-section-kicker">{copy.capabilities.kicker}</div>
              <h2 id="capabilities-title">{copy.capabilities.line1}<br /><em>{copy.capabilities.line2}</em></h2>
            </div>
            <p>{copy.capabilities.paragraph}</p>
          </div>
          <div className="home-capability-grid">
            {capabilities.map((capability, position) => (
              <article className={`home-capability-card home-tone-${capability.tone}`} key={capability.title}>
                <div className="home-card-topline"><span>{padOrdinal(position + 1)}</span><span className="home-card-signal">{capability.signal}</span></div>
                <h3>{capability.title}</h3>
                <p>{capability.detail}</p>
                <div className="home-card-line" />
              </article>
            ))}
            <article className="home-capability-card home-capability-realtime home-tone-cyan">
              <div className="home-realtime-copy">
                <div className="home-card-topline"><span>{padOrdinal(capabilities.length + 1)}</span><span className="home-card-signal">{copy.capabilities.realtime.signal}</span></div>
                <h3>{copy.capabilities.realtime.title}</h3>
                <p>{copy.capabilities.realtime.detail}</p>
                <a className="home-realtime-link" href="#/dashboard/realtime">{copy.capabilities.realtime.link} <span aria-hidden="true">→</span></a>
              </div>
              <div className="home-realtime-flow" aria-hidden="true">
                <div className="home-realtime-flow-head"><span>{copy.capabilities.realtime.flowHead[0]}</span><i /><span>{copy.capabilities.realtime.flowHead[1]}</span></div>
                <div className="home-realtime-stages">
                  {copy.capabilities.realtime.stages.map(([name, detail], index) => (
                    <div className={`home-realtime-stage home-realtime-stage-${index + 1}`} key={name}>
                      <span>{padOrdinal(index + 1)}</span>
                      <strong>{name}</strong>
                      <small>{detail}</small>
                    </div>
                  ))}
                </div>
                <div className="home-realtime-flow-foot"><span>{copy.capabilities.realtime.flowFootLeft}</span><b>{copy.capabilities.realtime.flowFootRight}</b></div>
              </div>
            </article>
          </div>
          <div className="home-system-map" id="home-system" aria-label={copy.systemMap.aria}>
            <div className="home-system-map-heading">
              <div>
                <div className="home-section-kicker">{copy.systemMap.kicker}</div>
                <h3>{systemMapLayerCount(language, systemLayers.length)}{copy.systemMap.headingTail}<br /><em>{copy.systemMap.headingEm}</em></h3>
              </div>
              <p>{systemMapSentence(language, systemLayers.map((layer) => layer.summary))}</p>
            </div>
            <div className="home-system-layer-grid">
              {systemLayers.map((layer, position) => (
                <article className={`home-system-layer home-tone-${layer.tone}`} key={layer.title}>
                  <div className="home-system-layer-topline"><span>{padOrdinal(position + 1)}</span><b>{layer.route}</b></div>
                  <div className="home-system-layer-label">{layer.label}</div>
                  <h4>{layer.title}</h4>
                  <p>{layer.detail}</p>
                  <div className="home-system-layer-tags">
                    {layer.tags.map((tag) => <code key={tag}>{tag}</code>)}
                  </div>
                </article>
              ))}
            </div>
            <div className="home-system-route" aria-label={copy.systemMap.routeAria}>
              <span>{copy.systemMap.route[0]}</span><i aria-hidden="true">→</i><span>{copy.systemMap.route[1]}</span><i aria-hidden="true">→</i><span>{copy.systemMap.route[2]}</span><i aria-hidden="true">→</i><span>{copy.systemMap.route[3]}</span>
            </div>
          </div>
        </section>

        <section className="home-section home-workflow-section" id="home-workflow" aria-labelledby="workflow-title">
          <div className="home-section-heading home-section-heading-tight">
            <div>
              <div className="home-section-kicker">{copy.workflow.kicker}</div>
              <h2 id="workflow-title">{copy.workflow.line1}<br /><em>{copy.workflow.line2}</em></h2>
            </div>
            <p>{copy.workflow.paragraph}</p>
          </div>
          <div className="home-workflow-track">
            {workflow.map((item, index) => (
              <div className="home-workflow-item" key={item.title}>
                <div className="home-workflow-marker"><span>{padOrdinal(index + 1)}</span>{index < workflow.length - 1 && <i aria-hidden="true" />}</div>
                <div className="home-workflow-label">{item.label}</div>
                <h3>{item.title}</h3>
                <p>{item.detail}</p>
              </div>
            ))}
          </div>
        </section>

        <section className="home-section home-replay-section" id="home-replay" aria-labelledby="replay-title">
          <div className="home-section-heading home-section-heading-tight">
            <div>
              <div className="home-section-kicker">{copy.replay.kicker}</div>
              <h2 id="replay-title">{copy.replay.line1}<br /><em>{copy.replay.line2}</em></h2>
            </div>
            <p>{copy.replay.paragraph}</p>
          </div>

          <div className="home-replay-toolbar">
            <span className={`home-replay-source ${replaySourceClass}`}>
              <i aria-hidden="true" /> {replaySourceLabel}
            </span>
            <button
              className="home-replay-refresh"
              type="button"
              onClick={handleReplayRefresh}
              disabled={!canRefreshReplay}
            >
              {copy.replay.refresh}
            </button>
          </div>

          <div className={`home-replay-shell ${replayState === "auth" ? "home-replay-shell-auth" : ""}`}>
            <div className="home-replay-runs" aria-label={copy.replay.runsAria}>
              {replayState === "auth" ? (
                <div className="home-replay-auth">
                  <p className="home-replay-hint">{copy.replay.authHint}</p>
                  <a className="home-replay-auth-link" href="#/dashboard">{copy.replay.authLink}</a>
                </div>
              ) : hasReplayRuns ? (
                replays.map((run) => (
                  <button
                    className={`home-replay-run ${activeReplay?.id === run.id ? "home-replay-run-active" : ""}`}
                    type="button"
                    key={run.id}
                    onClick={() => selectReplay(run)}
                    aria-pressed={activeReplay?.id === run.id}
                  >
                    <span className={`home-replay-badge home-replay-badge-${run.status}`}>{replayStatusLabel(run.status, language)}</span>
                    <strong title={run.taskId}>{shortReplayId(run.taskId || copy.replay.taskFallback)}</strong>
                    <small>{shortReplayId(run.subtaskId || copy.replay.subtaskFallback)} · {run.completedSteps}/{run.stepTotal}{copy.replay.stepsSuffix}</small>
                    <span className="home-replay-run-age">{replayAge(run.updatedAt, nowMs, language)}</span>
                  </button>
                ))
              ) : probe !== "reachable" ? (
                <p className="home-replay-hint">{copy.replay.offlineHint}</p>
              ) : replayState === "loading" ? (
                <p className="home-replay-hint">{copy.replay.loadingHint}</p>
              ) : replayState === "error" ? (
                <div className="home-replay-error">
                  <p className="home-replay-hint">{copy.replay.errorHint}</p>
                  <button type="button" onClick={handleReplayRefresh}>{copy.replay.retry}</button>
                </div>
              ) : replayState === "empty" ? (
                <p className="home-replay-hint">{copy.replay.emptyHint}</p>
              ) : (
                <p className="home-replay-hint">{copy.replay.loadingHint}</p>
              )}
            </div>

            <div className={`home-replay-stage ${activeReplay ? "" : "home-replay-stage-idle"}`} aria-live="polite">
              {activeReplay ? (
                <>
                  <div className="home-replay-stage-top">
                    <div className="home-replay-title">
                      <span className={`home-replay-badge home-replay-badge-${activeReplay.status}`}>{replayStatusLabel(activeReplay.status, language)}</span>
                      <strong title={activeReplay.taskId}>{shortReplayId(activeReplay.taskId || copy.replay.taskFallback)}</strong>
                      <small>{shortReplayId(activeReplay.subtaskId || copy.replay.subtaskFallback)} · {copy.replay.updatedPrefix}{replayAge(activeReplay.updatedAt, nowMs, language)}</small>
                    </div>
                    <span className="home-replay-counter">{replayCursorIndex + 1} / {replaySteps.length}</span>
                  </div>

                  <input
                    className="home-replay-scrubber"
                    type="range"
                    min={0}
                    max={Math.max(0, replaySteps.length - 1)}
                    step={1}
                    value={replayCursorIndex}
                    aria-label={copy.replay.scrubberAria}
                    onChange={(event) => {
                      setReplayPlaying(false);
                      setReplayCursor(Number(event.target.value));
                    }}
                  />

                  <ol className="home-replay-timeline">
                    {replaySteps.map((step, index) => {
                      const summary = cleanReplaySummary(step.summary);
                      return (
                        <li key={`${step.index}-${index}`}>
                          <button
                            className={`home-replay-step ${index === replayCursorIndex ? "home-replay-step-current" : ""} ${index < replayCursorIndex ? "home-replay-step-past" : ""} ${index > replayCursorIndex ? "home-replay-step-future" : ""}`}
                            type="button"
                            onClick={() => {
                              setReplayCursor(index);
                              setReplayPlaying(false);
                            }}
                            aria-current={index === replayCursorIndex ? "step" : undefined}
                          >
                            <span className={`home-replay-dot home-replay-dot-${step.status}`} aria-hidden="true" />
                            <span className="home-replay-step-ordinal">{padOrdinal(step.index + 1)}</span>
                            <span className="home-replay-step-copy">
                              <strong>{step.agent || copy.replay.executorFallback}</strong>
                              <small title={summary || undefined}>{summary || replayStatusLabel(step.status, language)}</small>
                            </span>
                            <span className="home-replay-step-meta">
                              <em className={`home-replay-step-status home-replay-step-status-${step.status}`}>{replayStatusLabel(step.status, language)}</em>
                              <time>{formatReplayDuration(step.durationMs)}</time>
                            </span>
                          </button>
                        </li>
                      );
                    })}
                  </ol>

                  <div className="home-replay-controls">
                    <button
                      type="button"
                      onClick={() => {
                        setReplayPlaying(false);
                        setReplayCursor(Math.max(0, replayCursorIndex - 1));
                      }}
                      disabled={replayCursorIndex === 0}
                      aria-label={copy.replay.prevAria}
                    >
                      ←
                    </button>
                    <button
                      className="home-replay-play"
                      type="button"
                      onClick={toggleReplay}
                      aria-pressed={replayPlaying}
                    >
                      {replayPlaying ? copy.replay.pauseLabel : copy.replay.playLabel}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setReplayPlaying(false);
                        setReplayCursor(Math.min(replaySteps.length - 1, replayCursorIndex + 1));
                      }}
                      disabled={replayCursorIndex >= replaySteps.length - 1}
                      aria-label={copy.replay.nextAria}
                    >
                      →
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setReplayPlaying(false);
                        setReplayCursor(0);
                      }}
                      disabled={replayCursorIndex === 0}
                    >
                      {copy.replay.resetLabel}
                    </button>
                    <span className="home-replay-progress-label">
                      {currentReplayStep
                        ? `${currentReplayStep.agent || copy.replay.stepFallback} · ${replayStatusLabel(currentReplayStep.status, language)} · ${formatReplayDuration(currentReplayStep.durationMs)}`
                        : ""}
                    </span>
                  </div>

                  {currentReplayStep ? (
                    <p className="home-replay-current">
                      {currentReplaySummary || copy.replay.noSummary}
                    </p>
                  ) : null}
                </>
              ) : (
                <p className="home-replay-hint home-replay-stage-empty">
                  {replayState === "auth"
                    ? copy.replay.stageEmptyAuth
                    : replayState === "empty"
                      ? copy.replay.stageEmptyEmpty
                      : probe === "reachable"
                        ? copy.replay.stageEmptyError
                        : copy.replay.stageEmptyOffline}
                </p>
              )}
            </div>
          </div>
        </section>

        <section className="home-section home-scenarios-section" id="home-scenarios" aria-labelledby="scenarios-title">
          <div className="home-section-heading home-section-heading-tight">
            <div>
              <div className="home-section-kicker">{copy.scenarios.kicker}</div>
              <h2 id="scenarios-title">{copy.scenarios.line1}<br /><em>{copy.scenarios.line2}</em></h2>
            </div>
            <a className="home-inline-link" href={primaryCta.href}>
              {primaryIsDashboard ? copy.scenarios.inlineDashboard : copy.scenarios.inlineWorkflow}{" "}
              <span aria-hidden="true">{primaryIsDashboard ? "↗" : "↓"}</span>
            </a>
          </div>
          <div className="home-scenario-grid">
            {scenarios.map((scenario) => (
              <article className="home-scenario-card" key={scenario.tag}>
                <span className="home-scenario-tag">{scenario.tag}</span>
                <h3>{scenario.title}</h3>
                <p>{scenario.detail}</p>
                <strong>{scenario.value}</strong>
              </article>
            ))}
          </div>
        </section>

        <section className="home-final-cta" aria-label={copy.finalCta.aria}>
          <div>
            <div className="home-section-kicker">{copy.finalCta.kicker}</div>
            <h2>{copy.finalCta.line1}<br /><em>{copy.finalCta.line2}</em></h2>
          </div>
          <div className="home-final-actions">
            <a className="home-button home-button-primary" href={primaryCta.href}>
              {primaryCta.label} <span aria-hidden="true">{primaryArrow}</span>
            </a>
            <span>{primaryCta.note}</span>
          </div>
        </section>

        <footer className="home-footer">
          <span>{copy.footer.left}</span>
          <span>{copy.footer.right}</span>
          <a className="home-footer-top" href="#home-overview">
            {copy.footer.backToTop} <span aria-hidden="true">↑</span>
          </a>
        </footer>
      </div>
    </main>
  );
}
