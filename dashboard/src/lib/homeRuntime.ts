/**
 * Runtime-surface plumbing for the product overview (`src/pages/HomePage.tsx`).
 *
 * The overview is also published as a public, static showcase: a plain nginx
 * host serves the SPA shell for any path, so `/dashboard/api/health` can answer
 * with HTML or a 502 instead of the Gateway's snapshot. The page used to mount
 * `useGrpcWeb({ enabled: true })` unconditionally, which opened a WatchTask
 * stream and retried forever against a backend that was never going to answer.
 *
 * Everything below is pure so `tests/homeRuntime.test.mjs` can pin the
 * behaviour without a browser: the probe classifier, the poll schedule, the
 * mode/badge mapping and the sync-age formatter.
 */

/** Endpoint probed before any gRPC-Web traffic is attempted. */
export const RUNTIME_PROBE_PATH = "/dashboard/api/health";
/** Abort the probe after this long — a hanging backend must not stall the page. */
export const RUNTIME_PROBE_TIMEOUT_MS = 2500;
/** Steady-state refresh cadence once the Gateway has answered. */
export const RUNTIME_POLL_INTERVAL_MS = 30_000;
/** First backoff step after a failed poll. */
export const RUNTIME_RETRY_BASE_MS = 15_000;
/** Backoff ceiling. */
export const RUNTIME_RETRY_MAX_MS = 120_000;
/** Consecutive poll failures after which polling stops instead of hammering. */
export const RUNTIME_MAX_FAILURES = 3;
/** Document title while the overview is mounted. */
export const HOME_DOCUMENT_TITLE = "UltimateAgents — 通用智能体运行时";

/** Copy language for the product overview (the operations shell keeps its own UI language). */
export type HomeLanguage = "zh" | "en";

export function homeDocumentTitle(language: HomeLanguage): string {
  return language === "en" ? "UltimateAgents — general agent runtime" : HOME_DOCUMENT_TITLE;
}

/** `probing` is the pre-probe state; the other two are the probe's verdicts. */
export type ProbeState = "probing" | "reachable" | "absent";
/** What the runtime card is allowed to claim. */
export type ShowcaseRuntimeMode = "checking" | "connecting" | "live" | "stalled" | "preview";
export type ShowcaseRuntimeBadge =
  | "检测中" | "同步中" | "实时" | "离线" | "静态预览"
  | "CHECKING" | "SYNCING" | "LIVE" | "OFFLINE" | "PREVIEW";
/** The subset of `useGrpcWeb`'s connection state this page reacts to. */
export type TransportState = "connected" | "connecting" | "reconnecting" | "error" | "disconnected";

/**
 * A SPA fallback answers `/dashboard/api/health` with 200 `text/html`, and a
 * missing upstream answers 502 with an nginx error page. Only a 2xx response
 * that actually claims JSON may be treated as "the Gateway is here".
 */
export function classifyProbeResponse(status: number, contentType: string | null): "reachable" | "absent" {
  const isSuccess = status >= 200 && status < 300;
  const claimsJson = (contentType ?? "").toLowerCase().includes("application/json");
  return isSuccess && claimsJson ? "reachable" : "absent";
}

/** Probe the dashboard API. Never throws: a network error means "absent". */
export async function probeGateway(
  fetchImpl: typeof fetch = fetch,
  signal?: AbortSignal,
  token?: string | null,
): Promise<"reachable" | "absent"> {
  try {
    const headers: Record<string, string> = { accept: "application/json" };
    if (token) headers.authorization = `Bearer ${token}`;
    const response = await fetchImpl(RUNTIME_PROBE_PATH, {
      signal,
      headers,
      credentials: "same-origin",
    });
    return classifyProbeResponse(response.status, response.headers.get("content-type"));
  } catch {
    // Abort or transport failure: the Gateway cannot serve this page.
    return "absent";
  }
}

/**
 * The card may only say LIVE when the transport is up *and* nothing is
 * currently failing; an unknown probe means CHECKING, an absent one PREVIEW.
 * Once the poll budget is spent the page stops trying, so the card must stop
 * saying SYNCING: it is stalled, and only a manual retry can revive it.
 */
export function showcaseRuntimeMode(input: {
  probe: ProbeState;
  connected: boolean;
  consecutiveFailures: number;
}): ShowcaseRuntimeMode {
  if (input.probe === "probing") return "checking";
  if (input.probe === "absent") return "preview";
  if (shouldStopPolling(input.consecutiveFailures)) return "stalled";
  if (input.connected && input.consecutiveFailures === 0) return "live";
  return "connecting";
}

/**
 * Whether the poll loop should be running in this mode. The loop is keyed on
 * the mode, so it stops when the card says OFFLINE *and* restarts by itself if
 * a manual retry brings the Gateway back (the mode flips back to live).
 */
export function pollingActive(mode: ShowcaseRuntimeMode): boolean {
  return mode === "live" || mode === "connecting";
}

export function runtimeBadge(mode: ShowcaseRuntimeMode, language: HomeLanguage = "zh"): ShowcaseRuntimeBadge {
  if (language === "en") {
    switch (mode) {
      case "live": return "LIVE";
      case "connecting": return "SYNCING";
      case "stalled": return "OFFLINE";
      case "preview": return "PREVIEW";
      default: return "CHECKING";
    }
  }
  switch (mode) {
    case "live":
      return "实时";
    case "connecting":
      return "同步中";
    case "stalled":
      return "离线";
    case "preview":
      return "静态预览";
    default:
      return "检测中";
  }
}

export function runtimeStatusLabel(mode: ShowcaseRuntimeMode, language: HomeLanguage = "zh"): string {
  if (language === "en") {
    switch (mode) {
      case "live": return "Gateway transport connected";
      case "connecting": return "Connecting to Gateway transport";
      case "stalled": return "Gateway stopped answering";
      case "preview": return "Static preview · no Gateway behind this host";
      default: return "Checking for a Gateway";
    }
  }
  switch (mode) {
    case "live":
      return "网关传输已连接";
    case "connecting":
      return "正在连接网关传输";
    case "stalled":
      return "网关已停止响应";
    case "preview":
      return "静态预览 · 此主机未连接网关";
    default:
      return "正在检测网关";
  }
}

export function transportLabel(state: TransportState, language: HomeLanguage = "zh"): string {
  if (language === "en") {
    switch (state) {
      case "connected": return "Gateway transport connected";
      case "connecting": return "Connecting to Gateway transport";
      case "reconnecting": return "Reconnecting to Gateway transport";
      case "error": return "Gateway needs attention";
      default: return "Gateway transport disconnected";
    }
  }
  switch (state) {
    case "connected":
      return "网关传输已连接";
    case "connecting":
      return "正在连接网关传输";
    case "reconnecting":
      return "正在重新连接网关传输";
    case "error":
      return "网关连接需要检查";
    default:
      return "网关传输已断开";
  }
}

/** 0 (healthy) → the steady cadence; each failure doubles the wait, capped. */
export function nextPollDelay(consecutiveFailures: number): number {
  if (consecutiveFailures <= 0) return RUNTIME_POLL_INTERVAL_MS;
  const backoff = RUNTIME_RETRY_BASE_MS * 2 ** (consecutiveFailures - 1);
  return Math.min(RUNTIME_RETRY_MAX_MS, backoff);
}

/** Stop polling entirely rather than retry forever on a dead origin. */
export function shouldStopPolling(consecutiveFailures: number): boolean {
  return consecutiveFailures >= RUNTIME_MAX_FAILURES;
}

/** Human-readable freshness; a clock skew in the past reads as "just now". */
export function formatSyncAge(timestamp: number | null, now: number, language: HomeLanguage = "zh"): string {
  if (language === "en") {
    if (timestamp === null) return "waiting for first sync";
    const seconds = Math.max(0, Math.round((now - timestamp) / 1000));
    if (seconds < 5) return "just now";
    if (seconds < 60) return `${seconds}s ago`;
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;
    return `${Math.floor(minutes / 60)}h ago`;
  }
  if (timestamp === null) return "等待首次同步";
  const seconds = Math.max(0, Math.round((now - timestamp) / 1000));
  if (seconds < 5) return "刚刚";
  if (seconds < 60) return `${seconds} 秒前`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes} 分钟前`;
  return `${Math.floor(minutes / 60)} 小时前`;
}

/** Where the operations shell lives inside this SPA. */
export const DASHBOARD_HREF = "#/dashboard";
/** The section a visitor can read instead when the shell has no backend. */
export const WORKFLOW_HREF = "#home-workflow";

export type ShowcaseCta = {
  /** Button text. */
  label: string;
  /** Where it goes. */
  href: string;
  /** One line under the button explaining what that destination is. */
  note: string;
};

/**
 * The call to action must not promise a dashboard this host cannot serve.
 *
 * On the public showcase (a static nginx host with no orchestrator) the primary
 * button used to say "Open operations dashboard" next to the claim "real Gateway
 * connection · live task events" — and `/dashboard` there renders a shell pinned
 * at OFFLINE that retries forever. Only a reachable Gateway (probe `reachable`)
 * may be advertised as a dashboard; everything else sends the visitor to the
 * workflow section and says why.
 */
export function showcasePrimaryCta(mode: ShowcaseRuntimeMode, language: HomeLanguage = "zh"): ShowcaseCta {
  if (language === "en") {
    if (mode === "stalled") {
      return {
        label: "Open operations dashboard",
        href: DASHBOARD_HREF,
        note: "Gateway stopped answering on this host: the dashboard reports OFFLINE until it recovers.",
      };
    }
    if (mode === "live" || mode === "connecting") {
      return {
        label: "Open operations dashboard",
        href: DASHBOARD_HREF,
        note: mode === "live" ? "Connected Gateway · live task events" : "Gateway reachable · connecting the event stream",
      };
    }
    return {
      label: "Explore the execution loop",
      href: WORKFLOW_HREF,
      note: "No Gateway on this host: the operations dashboard runs from a local or cluster deployment.",
    };
  }
  if (mode === "stalled") {
    // The probe did find a Gateway here, so the dashboard is the right
    // destination — but it is offline right now, and the note has to say so
    // instead of borrowing the "connected" claim.
    return {
      label: "打开运营面板",
      href: DASHBOARD_HREF,
      note: "此主机上的网关已停止响应：恢复前，运营面板会显示离线状态。",
    };
  }
  const transportReady = mode === "live" || mode === "connecting";
  if (transportReady) {
    return {
      label: "打开运营面板",
      href: DASHBOARD_HREF,
      note:
        mode === "live"
          ? "网关已连接 · 实时同步任务事件"
          : "网关可访问 · 正在连接事件流",
    };
  }
  return {
    label: "查看执行闭环",
    href: WORKFLOW_HREF,
    note: "此主机未连接网关：运营面板需在本地或集群部署中运行。",
  };
}

/** Two-digit ordinal for a 1-based position: 1 → "01", 12 → "12". */
export function padOrdinal(position: number): string {
  if (!Number.isInteger(position) || position < 1) {
    throw new RangeError(`ordinal positions are 1-based integers, got ${position}`);
  }
  return String(position).padStart(2, "0");
}

const COUNT_WORDS = [
  "Zero",
  "One",
  "Two",
  "Three",
  "Four",
  "Five",
  "Six",
  "Seven",
  "Eight",
  "Nine",
  "Ten",
  "Eleven",
  "Twelve",
] as const;

/** "Five" for 5; a count past the spelling table falls back to digits. */
export function countWord(count: number): string {
  if (!Number.isInteger(count) || count < 0) {
    throw new RangeError(`count must be a non-negative integer, got ${count}`);
  }
  return COUNT_WORDS[count] ?? String(count);
}

const CHINESE_COUNTS = ["零", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十"] as const;

/** "五" for 5; a count past ten falls back to digits. */
export function chineseCount(count: number): string {
  if (!Number.isInteger(count) || count < 0) {
    throw new RangeError(`count must be a non-negative integer, got ${count}`);
  }
  return CHINESE_COUNTS[count] ?? String(count);
}

/** How a Chinese sentence lists items: "入口、控制、执行、上下文和事件". */
export function joinChinese(items: readonly string[]): string {
  const list = items.map((item) => item.trim()).filter((item) => item.length > 0);
  const [first, ...rest] = list;
  if (first === undefined) return "";
  const last = rest.pop();
  if (last === undefined) return first;
  return rest.length > 0 ? `${first}、${rest.join("、")}和${last}` : `${first}和${last}`;
}

export type ShowcaseMetric = {
  /** The big number. */
  value: string;
  /** What it counts. */
  label: string;
};

/**
 * The four summary numbers, with the countable one derived from the data.
 *
 * "execution stages" used to be the literal `05` sitting next to a `workflow` array
 * of five steps, so adding a stage would have made the summary lie. The other three
 * are not counts of rendered items: one orchestration layer is an architectural
 * claim, worker scale is unbounded, and events are evaluated continuously.
 */
export function showcaseMetrics(workflowSteps: number, language: HomeLanguage = "zh"): readonly ShowcaseMetric[] {
  if (!Number.isInteger(workflowSteps) || workflowSteps < 1) {
    throw new RangeError(`workflowSteps must be a positive integer, got ${workflowSteps}`);
  }
  if (language === "en") {
    return [
      { value: "01", label: "orchestration layer" },
      { value: padOrdinal(workflowSteps), label: "execution stages" },
      { value: "∞", label: "worker scale path" },
      { value: "24/7", label: "event visibility" },
    ];
  }
  return [
    { value: "01", label: "编排层" },
    { value: padOrdinal(workflowSteps), label: "执行阶段" },
    { value: "∞", label: "工作节点扩展" },
    { value: "24/7", label: "事件可观测性" },
  ];
}
