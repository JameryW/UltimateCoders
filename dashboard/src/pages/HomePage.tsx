import { useCallback, useEffect, useRef, useState } from "react";
import { getStoredToken } from "@/hooks/useAuth";
import { useGrpcWeb } from "@/hooks/useGrpcWeb";
import { AGENT_MODES } from "@/lib/agentKinds";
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
  HOME_DOCUMENT_TITLE,
  RUNTIME_POLL_INTERVAL_MS,
  RUNTIME_PROBE_TIMEOUT_MS,
  chineseCount,
  formatSyncAge,
  joinChinese,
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

const capabilities = [
  {
    title: "DAG 任务编排",
    detail: "把编码、个人、研究或自动化需求拆成依赖清晰的执行图，按波次调度，并支持暂停、恢复和取消。",
    signal: "规划 → 调度 → 复核",
    tone: "mint",
  },
  {
    title: "能力感知工作节点",
    detail: "工作节点注册中心根据能力、负载和心跳选择执行者，从本地降级平滑扩展到多节点集群。",
    signal: "能力 + 负载匹配",
    tone: "blue",
  },
  {
    title: "混合检索 + 分层记忆",
    detail: "文本、语义与 AST 检索结合分层记忆共享上下文，让工程、个人、研究与自动化智能体都保有连续记忆。",
    signal: "文本 / 语义 / AST",
    tone: "violet",
  },
  {
    title: "运营面板优先的控制面",
    detail: "从运营面板提交任务、查看工作节点与执行事件，并控制暂停、恢复和取消。",
    signal: "运营面板 ↔ 网关",
    tone: "amber",
  },
  {
    title: "事件驱动恢复",
    detail: "任务状态通过事件广播、检查点与 WatchTask 实时同步；连接中断后仍可继续观察，不会丢失进度。",
    signal: "事件 + 检查点",
    tone: "rose",
  },
  {
    title: "从本地到集群",
    detail: "同一套产品可从本地内存降级、Docker 网关扩展到 NATS 与多工作节点部署，按规模渐进演进。",
    signal: "本地 → 分布式",
    tone: "teal",
  },
] as const;

const systemLayers = [
  {
    label: "交互界面",
    summary: "入口",
    title: "运营面板 + 任务服务",
    route: "意图进入",
    detail: "从运营面板提交任务并查看结果，通过 TaskService 控制同一个执行图。",
    tags: ["#/dashboard", "TaskService", "gRPC-Web"],
    tone: "mint",
  },
  {
    label: "控制平面",
    summary: "控制",
    title: "Rust 网关",
    route: "规划 + 协调",
    detail: "TaskService、WorkerService 和 WatchTask 把任务、能力和事件组织成一个控制面。",
    tags: ["DAG", "WorkerRegistry", "gRPC-Web"],
    tone: "blue",
  },
  {
    label: "执行平面",
    summary: "执行",
    title: "按能力匹配的工作节点",
    route: "调度 + 执行",
    detail: "按能力、负载和心跳选择工作节点，在隔离工作区运行 Claude Code、Codex 或 Grok Build。",
    tags: ["NATS", "sandbox", "multi-worker"],
    tone: "amber",
  },
  {
    label: "知识平面",
    summary: "上下文",
    title: "检索 + 记忆",
    route: "上下文注入",
    detail: "文本、语义与 AST 检索以及分层记忆，为每个子任务补齐跨仓库上下文。",
    tags: ["hybrid search", "TiKV", "Qdrant / PG"],
    tone: "violet",
  },
  {
    label: "事件平面",
    summary: "事件",
    title: "可回流的状态信号",
    route: "观察 + 恢复",
    detail: "任务事件、检查点与结果流回运营面板，执行过程可追踪、可恢复。",
    tags: ["WatchTask", "checkpoint", "TaskEvent"],
    tone: "teal",
  },
] as const;

const workflow = [
  { label: "意图", title: "描述要完成的变化", detail: "在运营面板输入自然语言任务。" },
  { label: "规划", title: "构建执行图", detail: "编排器生成带依赖关系的 DAG。" },
  { label: "执行", title: "调度给合适的工作节点", detail: "网关按能力和负载调度工作节点。" },
  { label: "观察", title: "实时同步每次状态变化", detail: "TaskEvent 通过 gRPC-Web 返回。" },
  { label: "恢复", title: "携带上下文继续执行", detail: "记忆、检查点与事件让执行可恢复。" },
] as const;

const scenarios = [
  {
    tag: "跨仓改造",
    title: "跨仓库升级",
    detail: "同时定位接口、工作节点和测试变更，保留依赖关系并统一汇总结果。",
    value: "从定位到合并，减少跨仓库往返",
  },
  {
    tag: "并行交付",
    title: "并行交付",
    detail: "将独立子任务分发给不同能力的工作节点，实时查看波次进度和负载。",
    value: "提高吞吐，同时保留可观察性",
  },
  {
    tag: "稳定运维",
    title: "故障与调试",
    detail: "事件、日志和任务状态集中在一个终端里，连接短暂中断也能继续追踪。",
    value: "失败可定位、可重试、可恢复",
  },
  {
    tag: "弹性扩展",
    title: "从本地到集群",
    detail: "先用本地降级模式验证流程，再接入 Docker 网关、NATS 和多实例工作节点。",
    value: "同一产品路径，逐步扩大规模",
  },
] as const;

/** In-page destinations, in document order: also the order the scroll-spy checks. */
const navSections = [
  { id: "home-overview", label: "概览" },
  { id: "home-showcase", label: "产品实景" },
  { id: "home-agent-modes", label: "智能体模式" },
  { id: "home-capabilities", label: "核心能力" },
  { id: "home-workflow", label: "执行流程" },
  { id: "home-replay", label: "执行回放" },
  { id: "home-scenarios", label: "应用场景" },
] as const;

const SHOWCASE_HREF = "#home-showcase";

const GATEWAY_STATUS_LABELS: Record<string, string> = {
  healthy: "正常",
  ok: "正常",
  degraded: "降级",
  unhealthy: "异常",
  offline: "离线",
  starting: "启动中",
  unknown: "未知",
};

function gatewayStatusLabel(status: string): string {
  return GATEWAY_STATUS_LABELS[status.toLowerCase()] ?? status;
}

const REPLAY_STATUS_LABELS: Record<string, string> = {
  completed: "已完成",
  running: "运行中",
  started: "已开始",
  retrying: "重试中",
  failed: "失败",
  pending: "等待中",
  paused: "已暂停",
  cancelled: "已取消",
  canceled: "已取消",
  succeeded: "成功",
  skipped: "已跳过",
};

function replayStatusLabel(status: string): string {
  return REPLAY_STATUS_LABELS[status.toLowerCase()] ?? "处理中";
}

type ReplayState = "idle" | "loading" | "ready" | "empty" | "auth" | "error";

function shortReplayId(value: string): string {
  if (value.length <= 18) return value;
  return `${value.slice(0, 9)}…${value.slice(-6)}`;
}

function replayAge(updatedAt: string | null, nowMs: number): string {
  if (!updatedAt) return "暂无时间";
  const parsed = Date.parse(updatedAt);
  if (!Number.isFinite(parsed)) return "暂无时间";
  return formatSyncAge(parsed, nowMs);
}

type RuntimeSnapshot = {
  gatewayStatus: string;
  gatewayVersion: string;
  taskTotal: number | null;
  lastSyncedAt: number | null;
};

const initialRuntime: RuntimeSnapshot = {
  gatewayStatus: "等待连接",
  gatewayVersion: "—",
  taskTotal: null,
  lastSyncedAt: null,
};

export default function HomePage() {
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
  const [activeSection, setActiveSection] = useState<string>(navSections[0].id);
  const [replays, setReplays] = useState<WorkflowReplayRun[]>([]);
  const [replayState, setReplayState] = useState<ReplayState>("idle");
  const [activeReplayId, setActiveReplayId] = useState<string | null>(null);
  const [replayCursor, setReplayCursor] = useState(0);
  const [replayPlaying, setReplayPlaying] = useState(false);
  const replayAbortRef = useRef<AbortController | null>(null);

  const mode = showcaseRuntimeMode({
    probe,
    connected: connectionState === "connected",
    consecutiveFailures,
  });
  const badge = runtimeBadge(mode);
  const isLive = mode === "live";
  const statusLabel = isLive ? transportLabel(connectionState) : runtimeStatusLabel(mode);
  const canRefresh = probe === "reachable";

  // Only a host that answered the probe may be advertised as a dashboard; on a
  // static showcase the primary action opens the execution loop and explains why.
  const primaryCta = showcasePrimaryCta(mode);
  const primaryIsDashboard = primaryCta.href === DASHBOARD_HREF;
  const primaryArrow = primaryIsDashboard ? "→" : "↓";
  const secondaryCta = primaryIsDashboard
    ? { label: "查看真实产品实景", href: SHOWCASE_HREF, arrow: "↓" }
    : { label: "打开运营面板", href: DASHBOARD_HREF, arrow: "→" };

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
      gatewayStatus: gatewayStatusLabel(health.value.status || "healthy"),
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
  }, []);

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
      ? "需要登录"
      : replayState === "loading" && !hasReplayRuns
        ? "正在加载回放"
        : hasReplayRuns || replayState === "empty"
          ? "来自事件流"
          : replayState === "error" && probe === "reachable"
            ? "读取失败"
            : probe !== "reachable"
              ? "网关离线"
              : "来自事件流";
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
  }, []);

  const toggleReplay = useCallback(() => {
    if (!activeReplay) return;
    if (replayPlaying) {
      setReplayPlaying(false);
      return;
    }
    if (replayCursor >= replaySteps.length - 1) setReplayCursor(0);
    setReplayPlaying(true);
  }, [activeReplay, replayCursor, replayPlaying, replaySteps.length]);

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

  // Title: the shell's <title> names the operations dashboard.
  useEffect(() => {
    const previousTitle = document.title;
    const previousLang = document.documentElement.lang;
    document.title = HOME_DOCUMENT_TITLE;
    document.documentElement.lang = "zh-CN";
    return () => {
      document.title = previousTitle;
      document.documentElement.lang = previousLang;
    };
  }, []);

  // Scroll-spy: the sticky header highlights the section in view.
  useEffect(() => {
    if (typeof IntersectionObserver === "undefined") return;
    const tracked = navSections
      .map((section) => document.getElementById(section.id))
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
        setActiveSection(first ? first.id : navSections[0].id);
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

  return (
    <main className="home-page">
      <div className="home-grid-glow" aria-hidden="true" />
      <a className="home-skip-link" href="#home-content">
        跳到主要内容
      </a>
      <header className="home-topbar">
        <div className="home-shell">
          <nav className="home-nav" aria-label="主导航">
            <a className="home-brand" href="#home-overview">
              <span className="home-brand-mark">UC</span>
              <span>
                <strong>UltimateAgents</strong>
                <small>通用智能体运行时</small>
              </span>
            </a>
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
                运营面板 <span aria-hidden="true">↗</span>
              </a>
            </div>
          </nav>
        </div>
        <div className="home-scroll-progress" aria-hidden="true" />
      </header>

      <div className="home-shell" id="home-content" tabIndex={-1}>
        <section className="home-hero" id="home-overview" aria-labelledby="home-hero-title">
          <div className="home-hero-copy">
            <div className="home-eyebrow"><span className="home-eyebrow-dot" /> 编排 · 执行 · 记忆</div>
            <h1 id="home-hero-title">从意图到<br /><em>可观察的执行。</em></h1>
            <p className="home-hero-lede">
              一个入口连接网关、工作节点、检索、记忆与实时决策，把编码、个人助理、研究与自动化任务变成可调度、可观察、可恢复的执行链。
            </p>
            <div className="home-hero-actions">
              <a className="home-button home-button-primary" href={primaryCta.href}>
                {primaryCta.label} <span aria-hidden="true">{primaryArrow}</span>
              </a>
              <a className="home-button home-button-secondary" href={secondaryCta.href}>
                {secondaryCta.label} <span aria-hidden="true">{secondaryCta.arrow}</span>
              </a>
            </div>
            <div className="home-trust-line">
              <span>一套运行时 · 多种智能体模式</span>
              <span className="home-trust-divider" />
              <span>本地优先 · 集群就绪</span>
            </div>
          </div>

          <div className="home-runtime-card" aria-label="实时运行时状态">
            <div className="home-runtime-topline">
              <span className={`home-status-dot ${isLive ? "home-status-dot-live" : ""}`} />
              <span>{statusLabel}</span>
              <span className={`home-runtime-mode ${isLive ? "home-runtime-mode-live" : ""}`}>
                {badge}
              </span>
              <button className="home-refresh-button" type="button" onClick={handleRefresh} disabled={isRefreshing || probe === "probing"}>
                {isRefreshing ? "同步中" : canRefresh && mode !== "stalled" ? "刷新" : "重试"}
              </button>
            </div>
            <div className="home-runtime-title">运行时状态</div>
            <div className="home-runtime-address">gRPC-Web · WatchTask · TaskService</div>
            <div className="home-runtime-divider" />
            <div className="home-runtime-grid">
              <div>
                <span>网关</span>
                <strong className={runtime.gatewayStatus === "正常" ? "home-live-text" : ""}>
                  {runtime.gatewayStatus}
                </strong>
              </div>
              <div><span>版本</span><strong>{runtime.gatewayVersion}</strong></div>
              <div><span>已观察任务</span><strong>{runtime.taskTotal ?? "—"}</strong></div>
              <div><span>事件流</span><strong className={isLive ? "home-live-text" : ""}>{isLive ? "监听中" : "待命"}</strong></div>
            </div>
            {mode === "preview" ? (
              <p className="home-runtime-hint">
                静态预览：此域名未连接网关，运行时数据来自最近一次成功快照。点击“重试”可重新探测。
              </p>
            ) : null}
            {mode === "stalled" ? (
              <p className="home-runtime-hint">
                网关已停止响应：自动刷新已暂停，卡片上的数据是最后一次成功快照。点击“重试”重新探测。
              </p>
            ) : null}
            <div className="home-runtime-foot">
              <span>实时快照 · {formatSyncAge(runtime.lastSyncedAt, nowMs)}</span>
              <span>
                {mode === "stalled"
                  ? "自动刷新已暂停"
                  : canRefresh
                    ? "每 30 秒自动刷新"
                    : "此主机无实时接口"}
              </span>
            </div>
          </div>
        </section>

        <div className="home-metrics" aria-label="产品概览指标">
          {showcaseMetrics(workflow.length).map((metric) => (
            <div key={metric.label}><strong>{metric.value}</strong><span>{metric.label}</span></div>
          ))}
        </div>

        <section className="home-section home-showcase-section" id="home-showcase" aria-labelledby="showcase-title">
          <div className="home-section-heading home-section-heading-tight">
            <div>
              <div className="home-section-kicker">产品实景 · 真实界面截图</div>
              <h2 id="showcase-title">看清每个界面，<br /><em>再观察它如何思考。</em></h2>
            </div>
            <div className="home-showcase-aside">
              <p>从登录到指挥台，再到实时决策与安全降级：这里全部取自真实运行界面的功能截图。切换右侧画面，或点击任意一张查看全尺寸。</p>
              <div className="home-showcase-meta" aria-label="截图集元数据">
                <span>{PRODUCT_SCREENSHOTS.length} 张功能截图</span>
                <span>真实运行界面</span>
                <span>点击放大查看 ↗</span>
              </div>
            </div>
          </div>
          <ProductTour />
        </section>

        <section className="home-section" id="home-agent-modes" aria-labelledby="agent-modes-title">
          <div className="home-section-heading">
            <div>
              <div className="home-section-kicker">一套运行时 · 多种智能体</div>
              <h2 id="agent-modes-title">编码、个人助理，<br /><em>以及其间的一切。</em></h2>
            </div>
            <p>智能体类型描述任务意图，适配器决定执行引擎。团队可以用同一套网关、工作节点、记忆与审计能力承载个人助理、研究、自动化和软件交付。</p>
          </div>
          <div className="home-capability-grid home-agent-mode-grid">
            {AGENT_MODES.map((mode, position) => (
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
              <div className="home-section-kicker">产品全景</div>
              <h2 id="capabilities-title">一套系统，<br /><em>连接每一层能力。</em></h2>
            </div>
            <p>不是单点的编码终端，而是一套可以从个人任务扩展到团队级、分布式执行的通用智能体基础设施。</p>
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
                <div className="home-card-topline"><span>{padOrdinal(capabilities.length + 1)}</span><span className="home-card-signal">WebRTC ↔ Valen-CUA-Preview</span></div>
                <h3>实时决策工作室</h3>
                <p>双向音视频与有序 JSON 共享一条全双工会话。本地 4 比特量化 Valen 模型在指令后的新帧上判断意图并定位屏幕目标；定位或意图未过阈值时只返回可读提示，不产生鼠标动作。</p>
                <a className="home-realtime-link" href="#/dashboard/realtime">打开实时决策工作室 <span aria-hidden="true">→</span></a>
              </div>
              <div className="home-realtime-flow" aria-hidden="true">
                <div className="home-realtime-flow-head"><span>观察</span><i /><span>行动</span></div>
                <div className="home-realtime-stages">
                  {[
                    ["帧输入", "H.264 + STIME"],
                    ["意图判断", "五类意图选择"],
                    ["目标定位", "边界框 + 命中点"],
                    ["安全策略", "阈值 + 白名单"],
                    ["命令输出", "computer.commands"],
                  ].map(([name, detail], index) => (
                    <div className={`home-realtime-stage home-realtime-stage-${index + 1}`} key={name}>
                      <span>{padOrdinal(index + 1)}</span>
                      <strong>{name}</strong>
                      <small>{detail}</small>
                    </div>
                  ))}
                </div>
                <div className="home-realtime-flow-foot"><span>全双工 · Opus / H.264 / 数据通道</span><b>本地 GPU · ≤ 1.2 秒</b></div>
              </div>
            </article>
          </div>
          <div className="home-system-map" id="home-system" aria-label="UltimateAgents 产品分层">
            <div className="home-system-map-heading">
              <div>
                <div className="home-section-kicker">产品分层</div>
                <h3>{chineseCount(systemLayers.length)}层架构，<br /><em>一个执行界面。</em></h3>
              </div>
              <p>
                {chineseCount(systemLayers.length)}层能力对应真实边界：
                {joinChinese(systemLayers.map((layer) => layer.summary))}。
              </p>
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
            <div className="home-system-route" aria-label="产品数据路径">
              <span>意图</span><i aria-hidden="true">→</i><span>任务 + DAG</span><i aria-hidden="true">→</i><span>工作节点</span><i aria-hidden="true">→</i><span>事件 + 记忆</span>
            </div>
          </div>
        </section>

        <section className="home-section home-workflow-section" id="home-workflow" aria-labelledby="workflow-title">
          <div className="home-section-heading home-section-heading-tight">
            <div>
              <div className="home-section-kicker">执行闭环</div>
              <h2 id="workflow-title">从请求到结果，<br /><em>每一步都有迹可循。</em></h2>
            </div>
            <p>每一个阶段都有明确的边界和事件：输入不再消失在黑盒里，工作节点也不再是不可见的后台进程。</p>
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
              <div className="home-section-kicker">执行回放</div>
              <h2 id="replay-title">每一步，<br /><em>都由证据重现。</em></h2>
            </div>
            <p>首页直接读取最近的工作流执行：逐步播放每一步的执行者、状态、摘要和耗时，不必先进入调试面板。</p>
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
              刷新回放
            </button>
          </div>

          <div className={`home-replay-shell ${replayState === "auth" ? "home-replay-shell-auth" : ""}`}>
            <div className="home-replay-runs" aria-label="最近的工作流执行">
              {replayState === "auth" ? (
                <div className="home-replay-auth">
                  <p className="home-replay-hint">回放与其它运营面板读取接口使用同一鉴权。登录后可查看真实工作流执行。</p>
                  <a className="home-replay-auth-link" href="#/dashboard">前往运营面板登录 →</a>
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
                    <span className={`home-replay-badge home-replay-badge-${run.status}`}>{replayStatusLabel(run.status)}</span>
                    <strong title={run.taskId}>{shortReplayId(run.taskId || "任务")}</strong>
                    <small>{shortReplayId(run.subtaskId || "子任务")} · {run.completedSteps}/{run.stepTotal} 步</small>
                    <span className="home-replay-run-age">{replayAge(run.updatedAt, nowMs)}</span>
                  </button>
                ))
              ) : probe !== "reachable" ? (
                <p className="home-replay-hint">连接网关后，这里会显示最近的工作流执行。静态预览仍可浏览上面的执行循环。</p>
              ) : replayState === "loading" ? (
                <p className="home-replay-hint">正在读取最近的工作流事件…</p>
              ) : replayState === "error" ? (
                <div className="home-replay-error">
                  <p className="home-replay-hint">回放数据暂时不可用。网关可能已恢复，但事件读取失败。</p>
                  <button type="button" onClick={handleReplayRefresh}>重试</button>
                </div>
              ) : replayState === "empty" ? (
                <p className="home-replay-hint">还没有可回放的工作流执行。包含执行步骤的任务完成后，每一步的进度事件会在这里组成时间线。</p>
              ) : (
                <p className="home-replay-hint">正在读取最近的工作流事件…</p>
              )}
            </div>

            <div className={`home-replay-stage ${activeReplay ? "" : "home-replay-stage-idle"}`} aria-live="polite">
              {activeReplay ? (
                <>
                  <div className="home-replay-stage-top">
                    <div className="home-replay-title">
                      <span className={`home-replay-badge home-replay-badge-${activeReplay.status}`}>{replayStatusLabel(activeReplay.status)}</span>
                      <strong title={activeReplay.taskId}>{shortReplayId(activeReplay.taskId || "任务")}</strong>
                      <small>{shortReplayId(activeReplay.subtaskId || "子任务")} · 更新于 {replayAge(activeReplay.updatedAt, nowMs)}</small>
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
                    aria-label="回放步骤"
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
                              <strong>{step.agent || "执行者"}</strong>
                              <small title={summary || undefined}>{summary || replayStatusLabel(step.status)}</small>
                            </span>
                            <span className="home-replay-step-meta">
                              <em className={`home-replay-step-status home-replay-step-status-${step.status}`}>{replayStatusLabel(step.status)}</em>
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
                      aria-label="上一步"
                    >
                      ←
                    </button>
                    <button
                      className="home-replay-play"
                      type="button"
                      onClick={toggleReplay}
                      aria-pressed={replayPlaying}
                    >
                      {replayPlaying ? "❚❚ 暂停" : "▶ 播放"}
                    </button>
                    <button
                      type="button"
                      onClick={() => {
                        setReplayPlaying(false);
                        setReplayCursor(Math.min(replaySteps.length - 1, replayCursorIndex + 1));
                      }}
                      disabled={replayCursorIndex >= replaySteps.length - 1}
                      aria-label="下一步"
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
                      ↺ 重置
                    </button>
                    <span className="home-replay-progress-label">
                      {currentReplayStep
                        ? `${currentReplayStep.agent || "步骤"} · ${replayStatusLabel(currentReplayStep.status)} · ${formatReplayDuration(currentReplayStep.durationMs)}`
                        : ""}
                    </span>
                  </div>

                  {currentReplayStep ? (
                    <p className="home-replay-current">
                      {currentReplaySummary || "该步骤没有记录摘要。"}
                    </p>
                  ) : null}
                </>
              ) : (
                <p className="home-replay-hint home-replay-stage-empty">
                  {replayState === "auth"
                    ? "登录后可在这里逐步查看真实工作流执行。"
                    : replayState === "empty"
                      ? "最近还没有工作流执行可回放。"
                      : probe === "reachable"
                        ? "回放数据暂时不可用，稍后重试。"
                        : "连接网关后可查看实时工作流回放。"}
                </p>
              )}
            </div>
          </div>
        </section>

        <section className="home-section home-scenarios-section" id="home-scenarios" aria-labelledby="scenarios-title">
          <div className="home-section-heading home-section-heading-tight">
            <div>
              <div className="home-section-kicker">应用价值</div>
              <h2 id="scenarios-title">为提示词背后的真实工作，<br /><em>提供可靠执行。</em></h2>
            </div>
            <a className="home-inline-link" href={primaryCta.href}>
              {primaryIsDashboard ? "打开实时面板" : "查看执行闭环"}{" "}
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

        <section className="home-final-cta" aria-label="打开运营面板">
          <div>
            <div className="home-section-kicker">随时开始</div>
            <h2>把下一个想法，<br /><em>变成可追踪的执行。</em></h2>
          </div>
          <div className="home-final-actions">
            <a className="home-button home-button-primary" href={primaryCta.href}>
              {primaryCta.label} <span aria-hidden="true">{primaryArrow}</span>
            </a>
            <span>{primaryCta.note}</span>
          </div>
        </section>

        <footer className="home-footer">
          <span>ULTIMATEAGENTS / 产品概览</span>
          <span>网关驱动 · 运营面板优先 · 工作节点就绪</span>
        </footer>
      </div>
    </main>
  );
}
