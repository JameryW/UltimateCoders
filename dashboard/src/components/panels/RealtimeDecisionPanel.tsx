import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
} from "react";
import { getStoredToken } from "@/hooks/useAuth";
import {
  PRESET_PROMPTS,
  buildDecideRequest,
  decisionActionHint,
  decisionActionLabel,
  decisionPipeline,
  decisionStatusText,
  describeFallback,
  describeIntent,
  formatAgeMs,
  formatCommand,
  formatDuration,
  formatLatency,
  formatPercent,
  formatVram,
  gatewayStatusText,
  parseApiError,
  parseDecision,
  parseRealtimeOverview,
  parseSessions,
  quantizationLabel,
  shortId,
  type RealtimeDecision,
  type RealtimeOverview,
  type RealtimeSession,
} from "@/lib/realtime";
import "../../styles/realtime.css";

const OVERVIEW_POLL_MS = 8000;
const MAX_UPLOAD_BYTES = 8 * 1024 * 1024;
const DEMO_IMAGE_URL = "/realtime/demo-settings.png";
const DEFAULT_PROMPT = PRESET_PROMPTS[0]!;

interface ImageSource {
  dataUrl: string;
  base64: string;
  mime: string;
  label: string;
}

interface DecisionContext {
  instruction: string;
  imageDataUrl: string;
}

interface HistoryEntry {
  id: string;
  at: number;
  instruction: string;
  decision: RealtimeDecision;
  imageDataUrl: string;
  imageBase64: string;
  imageMime: string;
  imageLabel: string;
}

interface SessionColumn {
  key: string;
  title: string;
  note: string;
}

const EMPTY_STAGES: SessionColumn[] = [
  { key: "frame", title: "H.264 / STIME 帧", note: "等待截图与指令" },
  { key: "intent", title: "意图判断", note: "Task intent choice" },
  { key: "grounding", title: "目标定位", note: "Bounding box + point" },
  { key: "policy", title: "安全策略", note: "Intent × grounding gates" },
  { key: "commands", title: "命令输出", note: "Allowlisted computer commands" },
];

function authHeaders(json = false): Record<string, string> {
  const headers: Record<string, string> = {};
  const token = getStoredToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  if (json) headers["Content-Type"] = "application/json";
  return headers;
}

async function responseError(response: Response): Promise<Error> {
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  const parsed = parseApiError(payload, response.status);
  if (response.status === 401) return new Error("需要 Dashboard 登录后读取实时状态");
  return new Error(parsed.message || parsed.code);
}

function fileToBase64(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("读取截图失败"));
    reader.onload = () => {
      const value = String(reader.result ?? "");
      const comma = value.indexOf(",");
      resolve(comma >= 0 ? value.slice(comma + 1) : value);
    };
    reader.readAsDataURL(blob);
  });
}

function clockLabel(epochMs: number): string {
  return new Date(epochMs).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function RealtimeDecisionPanel() {
  const [overview, setOverview] = useState<RealtimeOverview | null>(null);
  const [sessions, setSessions] = useState<RealtimeSession[]>([]);
  const [sessionsError, setSessionsError] = useState<string | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);

  const [image, setImage] = useState<ImageSource | null>(null);
  const [instruction, setInstruction] = useState(DEFAULT_PROMPT.prompt);
  const [pending, setPending] = useState(false);
  const [decision, setDecision] = useState<RealtimeDecision | null>(null);
  const [decisionContext, setDecisionContext] = useState<DecisionContext | null>(null);
  const [resultError, setResultError] = useState<string | null>(null);
  const [history, setHistory] = useState<HistoryEntry[]>([]);

  const pendingRef = useRef(false);
  const autoRanRef = useRef(false);
  const statusGeneration = useRef(0);

  const decisionOnline = Boolean(overview?.decision.reachable && overview.decision.loaded);
  const gatewayOnline = Boolean(overview?.gateway.reachable);

  const refresh = useCallback(async (silent = false) => {
    const generation = ++statusGeneration.current;
    if (!silent) setRefreshing(true);
    try {
      const [overviewResponse, sessionsResponse] = await Promise.all([
        fetch("/dashboard/api/realtime/overview", {
          headers: authHeaders(),
          cache: "no-store",
        }),
        fetch("/dashboard/api/realtime/sessions", {
          headers: authHeaders(),
          cache: "no-store",
        }),
      ]);
      if (!overviewResponse.ok) throw await responseError(overviewResponse);
      const nextOverview = parseRealtimeOverview(await overviewResponse.json());
      if (generation !== statusGeneration.current) return;
      setOverview(nextOverview);
      setStatusError(null);
      if (sessionsResponse.ok) {
        setSessions(parseSessions(await sessionsResponse.json()));
        setSessionsError(null);
      } else {
        const detail = await responseError(sessionsResponse);
        setSessions([]);
        setSessionsError(
          sessionsResponse.status === 401 ? "会话列表需要 Gateway 鉴权" : detail.message,
        );
      }
    } catch (error) {
      if (generation !== statusGeneration.current) return;
      setOverview(null);
      setSessions([]);
      setStatusError(error instanceof Error ? error.message : "无法读取实时状态");
    } finally {
      if (!silent) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    const initial = window.setTimeout(() => {
      void refresh(false);
    }, 0);
    const timer = window.setInterval(() => {
      void refresh(true);
    }, OVERVIEW_POLL_MS);
    return () => {
      window.clearTimeout(initial);
      window.clearInterval(timer);
    };
  }, [refresh]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const response = await fetch(DEMO_IMAGE_URL, { cache: "force-cache" });
        if (!response.ok) throw new Error("内置演示截图不可用");
        const blob = await response.blob();
        const base64 = await fileToBase64(blob);
        const mime = blob.type || "image/png";
        if (cancelled) return;
        setImage({
          dataUrl: `data:${mime};base64,${base64}`,
          base64,
          mime,
          label: "演示帧 · Settings",
        });
      } catch (error) {
        if (cancelled) return;
        setResultError(error instanceof Error ? error.message : "加载演示截图失败");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const runDecision = useCallback(
    async (rawInstruction: string, sourceImage: ImageSource) => {
      const text = rawInstruction.trim();
      if (!text || pendingRef.current) return;
      pendingRef.current = true;
      setPending(true);
      setResultError(null);
      try {
        const response = await fetch("/dashboard/api/realtime/decide", {
          method: "POST",
          headers: authHeaders(true),
          body: JSON.stringify(buildDecideRequest(text, sourceImage.base64)),
        });
        if (!response.ok) throw await responseError(response);
        const next = parseDecision(await response.json());
        setDecision(next);
        setDecisionContext({ instruction: text, imageDataUrl: sourceImage.dataUrl });
        setHistory((previous) =>
          [
            {
              id: `${next.decisionId}-${Date.now()}`,
              at: Date.now(),
              instruction: text,
              decision: next,
              imageDataUrl: sourceImage.dataUrl,
              imageBase64: sourceImage.base64,
              imageMime: sourceImage.mime,
              imageLabel: sourceImage.label,
            },
            ...previous,
          ].slice(0, 6),
        );
      } catch (error) {
        setResultError(error instanceof Error ? error.message : "决策请求失败");
      } finally {
        pendingRef.current = false;
        setPending(false);
      }
    },
    [],
  );

  // The first visit runs one bundled synthetic demo frame against the live
  // service. It never uploads or fabricates a decision when the model is down.
  useEffect(() => {
    if (autoRanRef.current) return;
    if (!overview?.decision.reachable || !overview.decision.loaded) return;
    if (!image || decision || pending || resultError) return;
    autoRanRef.current = true;
    const timer = window.setTimeout(() => {
      void runDecision(DEFAULT_PROMPT.prompt, image);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [overview, image, decision, pending, resultError, runDecision]);

  const selectPreset = (prompt: string) => {
    setInstruction(prompt);
    if (!image || pending || !decisionOnline) return;
    void runDecision(prompt, image);
  };

  const handleUpload = async (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type)) {
      setResultError("仅支持 PNG / JPEG / WebP 截图");
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      setResultError("截图超过 8 MiB 上限");
      return;
    }
    try {
      const base64 = await fileToBase64(file);
      setImage({
        dataUrl: `data:${file.type};base64,${base64}`,
        base64,
        mime: file.type,
        label: file.name.length > 24 ? `${file.name.slice(0, 21)}…` : file.name,
      });
      setDecision(null);
      setDecisionContext(null);
      setResultError(null);
    } catch (error) {
      setResultError(error instanceof Error ? error.message : "读取截图失败");
    }
  };

  const handleComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      if (image && !pending && decisionOnline) void runDecision(instruction, image);
    }
  };

  const restoreHistory = (entry: HistoryEntry) => {
    setInstruction(entry.instruction);
    setImage({
      dataUrl: entry.imageDataUrl,
      base64: entry.imageBase64,
      mime: entry.imageMime,
      label: entry.imageLabel,
    });
    setDecision(entry.decision);
    setDecisionContext({
      instruction: entry.instruction,
      imageDataUrl: entry.imageDataUrl,
    });
    setResultError(null);
  };

  const isStale = Boolean(
    decision &&
      (!decisionContext ||
        decisionContext.instruction !== instruction.trim() ||
        decisionContext.imageDataUrl !== image?.dataUrl),
  );

  const pipeline = useMemo(() => {
    if (!decision) return null;
    return decisionPipeline(decision);
  }, [decision]);

  const modelSizeLabel = decision?.image?.modelSize
    ? `${decision.image.modelSize[0]}×${decision.image.modelSize[1]}`
    : overview?.decision.maxImageEdge
      ? `${overview.decision.maxImageEdge} px`
      : "—";

  const vramRatio = useMemo(() => {
    const allocated = overview?.decision.vramAllocatedGib;
    const total = overview?.decision.vramTotalGib;
    if (!allocated || !total) return 0;
    return Math.min(1, Math.max(0, allocated / total));
  }, [overview]);

  const target = decision?.target ?? null;
  const showTarget = Boolean(target && decision && !pending);
  const targetTone = decision?.action === "click" ? "hit" : "guard";

  return (
    <section className="rt-panel" aria-label="实时决策工作室">
      <header className="rt-hero">
        <div className="rt-hero-main">
          <div className="rt-kicker">
            <span className="rt-kicker-tag">REALTIME MEDIA</span>
            <span>FULL-DUPLEX · VALEN DECISION MODEL</span>
          </div>
          <h2 className="rt-title">
            双脑实时决策<span>Observer + Actor</span>
          </h2>
          <p className="rt-lede">
            一条 WebRTC 连接同时承载双向音视频与有序 JSON 通道。Valen-CUA-Preview
            在指令到达后的新帧上完成意图判断与屏幕定位，先经过策略阈值与命令白名单，再写回帧关联的
            <code>computer.commands</code>。
          </p>
        </div>
        <div className="rt-hero-side">
          <div className="rt-hero-live">
            <i className={`rt-live-dot ${decisionOnline ? "is-on" : ""}`} aria-hidden="true" />
            <span>{decisionOnline ? "模型在线" : "模型离线"}</span>
            <button
              type="button"
              className={`rt-refresh ${refreshing ? "is-spinning" : ""}`}
              onClick={() => void refresh(false)}
              disabled={refreshing}
              aria-label="刷新实时状态"
            >
              ↻
            </button>
          </div>
          <div className="rt-hero-time">
            <span>LAST PROBE</span>
            <strong>
              {overview?.checkedAt ? clockLabel(Date.parse(overview.checkedAt)) : "--:--:--"}
            </strong>
          </div>
        </div>
      </header>

      <div className="rt-telemetry" aria-label="服务遥测">
        <div className={`rt-metric rt-metric-gateway ${gatewayOnline ? "is-online" : "is-offline"}`}>
          <div className="rt-metric-head">
            <i aria-hidden="true" />
            <span>Gateway media</span>
            <small>WebRTC</small>
          </div>
          <strong>{gatewayStatusText(
            overview?.gateway ?? {
              configuredUrl: "",
              reachable: false,
              status: "unknown",
              transport: "webrtc",
              sessions: 0,
              maxSessions: 0,
              error: null,
            },
          )}</strong>
          <p>
            {overview?.gateway.reachable
              ? `${overview.gateway.transport.toUpperCase()} 双向音视频 + 有序数据通道`
              : overview?.gateway.configuredUrl || "等待网关遥测"}
          </p>
        </div>
        <div className={`rt-metric rt-metric-decision ${decisionOnline ? "is-online" : "is-offline"}`}>
          <div className="rt-metric-head">
            <i aria-hidden="true" />
            <span>Valen decision</span>
            <small>{quantizationLabel(overview?.decision.quantization ?? "")}</small>
          </div>
          <strong>{decisionStatusText(
            overview?.decision ?? {
              configuredUrl: "",
              reachable: false,
              loaded: false,
              model: "",
              status: "loading",
              device: "",
              gpu: "",
              quantization: "",
              source: "",
              vramAllocatedGib: null,
              vramReservedGib: null,
              vramTotalGib: null,
              maxImageEdge: null,
              minClickConfidence: null,
              minIntentConfidence: null,
              loadSeconds: null,
              warmupSeconds: null,
              error: null,
            },
          )}</strong>
          <p>
            {overview?.decision.reachable
              ? `${overview.decision.device || "device ?"} · 输入上限 ${overview.decision.maxImageEdge ?? "—"} px · 预热 ${formatDuration(overview.decision.warmupSeconds)}`
              : "本地推理服务未连接"}
          </p>
        </div>
        <div className="rt-metric rt-metric-vram">
          <div className="rt-metric-head">
            <span>VRAM footprint</span>
            <small>{overview?.decision.gpu?.replace(/^NVIDIA /, "") || "GPU"}</small>
          </div>
          <strong>
            {formatVram(
              overview?.decision ?? { vramAllocatedGib: null, vramTotalGib: null },
            )}
          </strong>
          <div className="rt-vram-track" aria-hidden="true">
            <i style={{ width: `${Math.max(vramRatio * 100, vramRatio > 0 ? 4 : 0)}%` }} />
          </div>
          <p>4B 权重 · 4-bit NF4 · 预留 {overview?.decision.vramReservedGib?.toFixed(1) ?? "—"} GiB</p>
        </div>
        <div className="rt-metric rt-metric-policy">
          <div className="rt-metric-head">
            <span>Safety gates</span>
            <small>ALLOWLIST</small>
          </div>
          <strong>
            ≥ {formatPercent(overview?.decision.minClickConfidence ?? 0.25)}
            <em>/</em> ≥ {formatPercent(overview?.decision.minIntentConfidence ?? 0.15)}
          </strong>
          <p>定位 / 意图阈值 · move · click · label</p>
        </div>
      </div>

      {statusError && (
        <div className="rt-alert rt-alert-error" role="alert">
          <span aria-hidden="true">!</span>
          <div>
            <strong>实时状态读取失败</strong>
            <p>{statusError}</p>
          </div>
          <button type="button" onClick={() => void refresh(false)}>
            重试
          </button>
        </div>
      )}

      {overview && (!gatewayOnline || !decisionOnline) && (
        <div className="rt-alert rt-alert-warn" role="status">
          <span aria-hidden="true">◌</span>
          <div className="rt-alert-lines">
            {!decisionOnline && (
              <p>
                <strong>Valen 决策服务离线</strong>
                <code>pwsh scripts/run-decision-service.ps1 -Port 8088 -Quantization 4bit</code>
              </p>
            )}
            {!gatewayOnline && (
              <p>
                <strong>媒体网关离线</strong>
                <code>UC_MEDIA_AGENT=decision cargo run -p uc-grpc-server</code>
              </p>
            )}
          </div>
          <button type="button" onClick={() => void refresh(false)}>
            重新探测
          </button>
        </div>
      )}

      <div className="rt-workbench">
        <div className="rt-left-stack">
          <article className="rt-card rt-preview-card">
            <div className="rt-card-head">
              <div>
                <span className="rt-card-kicker">FRAME INTAKE</span>
                <h3>当前决策帧</h3>
              </div>
              <div className="rt-frame-tools">
                <span className="rt-frame-source" title={image?.label}>
                  {image?.label ?? "载入演示帧…"}
                </span>
                <label className="rt-upload-btn">
                  <span aria-hidden="true">⇧</span> 替换截图
                  <input
                    type="file"
                    accept="image/png,image/jpeg,image/webp"
                    onChange={(event) => void handleUpload(event)}
                    aria-label="上传待决策截图"
                  />
                </label>
              </div>
            </div>

            <div className="rt-stage" aria-busy={pending}>
              {image ? (
                <div className={`rt-stage-frame ${isStale ? "is-stale" : ""}`}>
                  <img src={image.dataUrl} alt="当前指令对应的屏幕截图" draggable={false} />
                  <span className="rt-corner tl" aria-hidden="true" />
                  <span className="rt-corner tr" aria-hidden="true" />
                  <span className="rt-corner bl" aria-hidden="true" />
                  <span className="rt-corner br" aria-hidden="true" />
                  {showTarget && target && decision && (
                    <>
                      <div
                        className={`rt-bbox rt-bbox-${targetTone}`}
                        style={{
                          left: `${target.bbox[0] * 100}%`,
                          top: `${target.bbox[1] * 100}%`,
                          width: `${(target.bbox[2] - target.bbox[0]) * 100}%`,
                          height: `${(target.bbox[3] - target.bbox[1]) * 100}%`,
                        }}
                        data-testid="rt-target-bbox"
                      >
                        <span className={`rt-bbox-tag ${target.bbox[1] < 0.07 ? "rt-bbox-tag-inside" : ""}`}>
                          {decision.action === "click" ? "HIT" : "GUARD"}{" "}
                          {formatPercent(target.confidence)}
                          {isStale ? " · PREV" : ""}
                        </span>
                      </div>
                      <span
                        className={`rt-point-raw rt-point-${targetTone}`}
                        style={{
                          left: `${target.point[0] * 100}%`,
                          top: `${target.point[1] * 100}%`,
                        }}
                        aria-hidden="true"
                      />
                    </>
                  )}
                  {pending && (
                    <div className="rt-stage-busy" role="status">
                      <span className="rt-scanline" aria-hidden="true" />
                      <strong>Valen 正在观察画面</strong>
                      <small>intent choice + bbox grounding</small>
                    </div>
                  )}
                  {!pending && decision && (
                    <span className={`rt-stage-verdict rt-stage-verdict-${decision.action}`}>
                      {decision.action === "click" && decision.pixel
                        ? `CLICK → (${decision.pixel.x}, ${decision.pixel.y})`
                        : "DISPLAY ONLY"}
                    </span>
                  )}
                </div>
              ) : (
                <div className="rt-stage-skeleton" role="status">
                  <span>FRAME BUFFER</span>
                  <small>正在读取演示截图…</small>
                </div>
              )}
            </div>

            <div className="rt-frame-foot">
              <span>H.264 / STIME → PyAV → {modelSizeLabel}</span>
              <span>
                <i className={image ? "is-on" : ""} aria-hidden="true" />
                {image ? `${image.mime.replace("image/", "").toUpperCase()} · 内存处理` : "等待帧"}
              </span>
            </div>
          </article>

          <article className="rt-card rt-composer">
            <div className="rt-card-head">
              <div>
                <span className="rt-card-kicker">INSTRUCTION COMPOSE</span>
                <h3>输入指令</h3>
              </div>
              <div className="rt-composer-actions">
                <span className="rt-kbd-hint">
                  <kbd>Ctrl</kbd>
                  <span>+</span>
                  <kbd>↵</kbd>
                </span>
                <button
                  type="button"
                  className={`rt-run-btn ${pending ? "is-busy" : ""}`}
                  onClick={() => {
                    if (image) void runDecision(instruction, image);
                  }}
                  disabled={!image || !instruction.trim() || pending || !decisionOnline}
                  title={
                    !decisionOnline
                      ? "Valen 决策服务离线"
                      : !image
                        ? "等待截图"
                        : pending
                          ? "推理中"
                          : "调用本地 Valen 决策服务"
                  }
                >
                  <span aria-hidden="true">{pending ? "◌" : "▷"}</span>
                  {pending ? "推理中…" : isStale ? "重新决策" : "运行决策"}
                </button>
              </div>
            </div>
            <textarea
              id="rt-instruction"
              className="rt-textarea"
              value={instruction}
              maxLength={2048}
              rows={2}
              spellCheck={false}
              onChange={(event) => setInstruction(event.target.value)}
              onKeyDown={handleComposerKeyDown}
              placeholder="例如：点击 外观 按钮 / Click on the Save button"
              aria-label="给决策模型的指令"
            />
            <div className="rt-presets" role="group" aria-label="指令预设">
              {PRESET_PROMPTS.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  className={`rt-preset rt-preset-${preset.tone} ${instruction === preset.prompt ? "is-active" : ""}`}
                  title={`${preset.prompt} — ${preset.expectation}`}
                  aria-pressed={instruction === preset.prompt}
                  onClick={() => selectPreset(preset.prompt)}
                  disabled={pending}
                >
                  <i aria-hidden="true" />
                  {preset.label}
                </button>
              ))}
            </div>
            <p className="rt-policy-note">
              <span aria-hidden="true">◇</span>
              仅当点击类指令、意图可执行且定位 ≥ {formatPercent(
                overview?.decision.minClickConfidence ?? 0.25,
              )} 时生成鼠标动作，其余情况只输出可读 label。
            </p>
            {resultError && (
              <div className="rt-inline-error" role="alert">
                <span aria-hidden="true">!</span>
                {resultError}
              </div>
            )}
          </article>
        </div>

        <div className="rt-right-stack">
          <article className={`rt-card rt-inspector ${decision ? `is-${decision.action}` : ""}`}>
            <div className="rt-card-head">
              <div>
                <span className="rt-card-kicker">DECISION OUTPUT</span>
                <h3>决策结果</h3>
              </div>
              <div className="rt-inspector-pills">
                {isStale && <span className="rt-pill rt-pill-stale">上次结果</span>}
                {decision && (
                  <span className="rt-pill rt-pill-model" title={decision.model}>
                    {shortId(decision.model, 18)}
                  </span>
                )}
              </div>
            </div>

            {!decision && pending && (
              <div className="rt-inspector-loading" role="status">
                <span className="rt-orbit" aria-hidden="true">
                  <i />
                </span>
                <strong>Valen-CUA-Preview 正在计算</strong>
                <p>读取 {modelSizeLabel} 帧，联合求解意图选择与目标定位…</p>
                <div className="rt-loading-lines" aria-hidden="true">
                  <i />
                  <i />
                  <i />
                </div>
              </div>
            )}

            {!decision && !pending && (
              <div className="rt-inspector-empty">
                <span className="rt-empty-glyph" aria-hidden="true">
                  ◇
                </span>
                <strong>等待一次决策</strong>
                <p>
                  选择上方预设或输入指令并运行。模型只在指令之后的新帧上触发一次，返回的命令会先经过帧引用与安全白名单校验。
                </p>
                <ul>
                  <li>
                    <i aria-hidden="true" /> 意图：5 类 choice
                  </li>
                  <li>
                    <i aria-hidden="true" /> 定位：bbox + point + confidence
                  </li>
                  <li>
                    <i aria-hidden="true" /> 输出：move / click / label
                  </li>
                </ul>
              </div>
            )}

            {decision && (
              <div className={`rt-decision ${isStale ? "is-stale" : ""}`} aria-live="polite">
                <div className={`rt-verdict rt-verdict-${decision.action}`}>
                  <div className="rt-verdict-icon" aria-hidden="true">
                    {decision.action === "click" ? "◎" : "◌"}
                  </div>
                  <div className="rt-verdict-copy">
                    <span>{decision.action === "click" ? "ACTION APPROVED" : "GUARDED FALLBACK"}</span>
                    <strong>{decisionActionLabel(decision.action)}</strong>
                    <p>{decisionActionHint(decision)}</p>
                  </div>
                  <div className="rt-verdict-latency">
                    <span>TOTAL</span>
                    <strong>{formatLatency(decision.latencyMs)}</strong>
                  </div>
                </div>

                <div className="rt-stat-grid">
                  <div className="rt-stat">
                    <span>意图 Intent</span>
                    <strong>{describeIntent(decision.intent)}</strong>
                    <small>置信度 {formatPercent(decision.intentConfidence)}</small>
                  </div>
                  <div className="rt-stat">
                    <span>定位 Grounding</span>
                    <strong>
                      {decision.target ? formatPercent(decision.target.confidence) : "—"}
                    </strong>
                    <small>
                      {decision.target ? `bbox ${decision.target.bbox.map((v) => v.toFixed(2)).join(" / ")}` : "未请求定位"}
                    </small>
                  </div>
                  <div className="rt-stat">
                    <span>落点 Pixel</span>
                    <strong>
                      {decision.pixel ? `${decision.pixel.x}, ${decision.pixel.y}` : "—"}
                    </strong>
                    <small>{decision.pixel ? "absolute · top-left origin" : "未产生鼠标命令"}</small>
                  </div>
                  <div className="rt-stat">
                    <span>推理 Tokens</span>
                    <strong>{decision.inputTokens ?? "—"}</strong>
                    <small>
                      阈值 {formatPercent(decision.minClickConfidence)} /{" "}
                      {formatPercent(decision.intentThreshold)}
                    </small>
                  </div>
                </div>

                {decision.action === "label" && (
                  <div className="rt-guard-note">
                    <span aria-hidden="true">⛨</span>
                    <p>
                      <strong>安全降级</strong>
                      {describeFallback(decision.fallbackReason) || "策略未通过"}
                      <em>未发出任何鼠标或键盘动作</em>
                    </p>
                  </div>
                )}

                <div className="rt-command-head">
                  <span>COMMAND CHAIN</span>
                  <small>
                    {decision.commands.length} 条 · 帧引用绑定 {shortId(decision.decisionId, 12)}
                  </small>
                </div>
                <ol className="rt-command-list">
                  {decision.commands.map((command, index) => {
                    const formatted = formatCommand(command);
                    const tone = formatted.kind === "computer.label" ? "guard" : "action";
                    return (
                      <li key={`${formatted.kind}-${index}`} className={`rt-command is-${tone}`}>
                        <span className="rt-command-index">0{index + 1}</span>
                        <div className="rt-command-body">
                          <strong>{formatted.kind}</strong>
                          <p>{formatted.detail}</p>
                        </div>
                        <span className="rt-command-state">
                          {tone === "action" ? "READY" : "DISPLAY"}
                        </span>
                      </li>
                    );
                  })}
                </ol>
                {decision.targetQuery && (
                  <div className="rt-query-line">
                    <span>TARGET QUERY</span>
                    <code>{decision.targetQuery}</code>
                    {decision.image?.source && <em>source · {decision.image.source}</em>}
                  </div>
                )}
              </div>
            )}
          </article>

          <article className="rt-card rt-pipeline-card">
            <div className="rt-card-head">
              <div>
                <span className="rt-card-kicker">GATED PATH</span>
                <h3>决策流水线</h3>
              </div>
              <span className={`rt-pipe-status ${decision ? (decision.action === "click" ? "is-hit" : "is-guard") : ""}`}>
                {pending ? "RUNNING" : decision ? (decision.action === "click" ? "ACTION" : "GUARDED") : "IDLE"}
              </span>
            </div>
            <ol className="rt-pipe-list">
              {EMPTY_STAGES.map((stage, index) => {
                const live = pipeline?.[index];
                return (
                  <li
                    key={stage.key}
                    className={`rt-pipe-step ${live ? `is-${live.tone}` : "is-idle"} ${isStale ? "is-stale" : ""}`}
                  >
                    <span className="rt-pipe-index">{String(index + 1).padStart(2, "0")}</span>
                    <div>
                      <strong>{stage.title}</strong>
                      <p>{live ? live.note : pending ? "计算中…" : stage.note}</p>
                    </div>
                    <i aria-hidden="true" />
                  </li>
                );
              })}
            </ol>
          </article>
        </div>
      </div>

      <div className="rt-lower-grid">
        <article className="rt-card rt-session-card">
          <div className="rt-card-head">
            <div>
              <span className="rt-card-kicker">SESSION MONITOR</span>
              <h3>实时媒体会话</h3>
            </div>
            <span className="rt-count-pill">
              <i className={gatewayOnline ? "is-on" : ""} aria-hidden="true" />
              {gatewayOnline ? `${sessions.length} 活跃` : "离线"}
            </span>
          </div>

          {sessionsError ? (
            <div className="rt-card-empty">
              <strong>会话列表不可用</strong>
              <p>{sessionsError}</p>
            </div>
          ) : !gatewayOnline ? (
            <div className="rt-card-empty">
              <strong>媒体网关未连接</strong>
              <p>
                启动 Gateway 并开启 <code>UC_MEDIA_AGENT=decision</code> 后，这里会显示
                WebRTC 会话的双向音视频包、数据事件与命令计数。
              </p>
            </div>
          ) : sessions.length === 0 ? (
            <div className="rt-card-empty">
              <strong>暂无活跃 WebRTC 会话</strong>
              <p>
                媒体端口在线，等待客户端通过 <code>POST /realtime/sd</code> 建立全双工会话。
              </p>
            </div>
          ) : (
            <div className="rt-session-list">
              {sessions.map((session) => (
                <div className="rt-session-row" key={session.id}>
                  <div className="rt-session-id">
                    <span className="rt-session-avatar" aria-hidden="true">
                      ◈
                    </span>
                    <div>
                      <strong>{shortId(session.id, 12)}</strong>
                      <small>
                        {session.state} · {session.connectionState} · {formatAgeMs(session.ageMs)}
                      </small>
                    </div>
                  </div>
                  <div className="rt-session-flows" aria-label="媒体包计数">
                    <span>
                      <b>A</b> {session.media.audioPacketsIn}↔{session.media.audioPacketsOut}
                    </span>
                    <span>
                      <b>V</b> {session.media.videoPacketsIn}↔{session.media.videoPacketsOut}
                    </span>
                    <span>
                      <b>D</b> {session.media.dataMessagesIn}↔{session.media.dataMessagesOut}
                    </span>
                  </div>
                  <div className="rt-session-cmds">
                    <span>
                      指令 <b>{session.stats.instructionsReceived}</b>
                    </span>
                    <span>
                      命令 <b>{session.stats.commandsIssued}</b>
                    </span>
                  </div>
                  <span className={`rt-session-state is-${session.state} ${session.safetyActive ? "is-safety" : ""}`}>
                    {session.safetyActive ? "SAFETY" : session.state}
                  </span>
                </div>
              ))}
            </div>
          )}
          <div className="rt-card-foot">
            <span>Gateway · {overview?.gateway.configuredUrl || "—"}</span>
            <span>帧接收 {sessions.reduce((sum, row) => sum + row.stats.framesReceived, 0)}</span>
          </div>
        </article>

        <article className="rt-card rt-history-card">
          <div className="rt-card-head">
            <div>
              <span className="rt-card-kicker">DECISION MEMORY</span>
              <h3>最近决策</h3>
            </div>
            <span className="rt-count-pill rt-count-quiet">{history.length} / 6</span>
          </div>
          {history.length === 0 ? (
            <div className="rt-card-empty">
              <strong>暂无本页记录</strong>
              <p>每次运行决策后，指令、动作与耗时保留在本页最近 6 条记录中，可点击回放覆盖层。</p>
            </div>
          ) : (
            <div className="rt-history-list">
              {history.map((entry) => (
                <button
                  key={entry.id}
                  type="button"
                  className={`rt-history-row ${decision?.decisionId === entry.decision.decisionId && decisionContext?.instruction === entry.instruction ? "is-current" : ""}`}
                  onClick={() => restoreHistory(entry)}
                >
                  <span className={`rt-history-dot is-${entry.decision.action}`} aria-hidden="true" />
                  <span className="rt-history-copy">
                    <strong>{entry.instruction}</strong>
                    <small>
                      {describeIntent(entry.decision.intent)} · {formatLatency(entry.decision.latencyMs)} ·{" "}
                      {clockLabel(entry.at)}
                    </small>
                  </span>
                  <span className={`rt-history-badge is-${entry.decision.action}`}>
                    {entry.decision.action === "click" ? "CLICK" : "LABEL"}
                  </span>
                </button>
              ))}
            </div>
          )}
        </article>
      </div>

      <footer className="rt-footnote">
        <span>
          <i aria-hidden="true" /> 只允许 <code>computer.move</code> / <code>computer.click</code> /{" "}
          <code>computer.label</code>
        </span>
        <span>指令与截图仅经本机 Dashboard → Gateway → Valen 服务处理，不落盘</span>
        <span>Frozen backbone · PyAV / bitsandbytes NF4 · Apache-2.0</span>
      </footer>
    </section>
  );
}
