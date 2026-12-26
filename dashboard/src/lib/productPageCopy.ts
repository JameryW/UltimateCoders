/**
 * Bilingual copy for the public product overview (`/`).
 *
 * The page is shipped in Chinese by default; the top-bar language switch swaps
 * this whole copy bundle and persists the choice under `uc_product_language`.
 * The operations shell keeps its own UI language: only this public product page
 * is translated here.
 */
import { chineseCount, joinChinese, type HomeLanguage } from "./homeRuntime.ts";

export type ProductLanguage = HomeLanguage;

export const PRODUCT_LANGUAGE_STORAGE_KEY = "uc_product_language";

const zh = {
  skipLink: "跳到主要内容",
  navAria: "主导航",
  brandTagline: "通用智能体运行时",
  navLabels: ["概览", "产品实景", "智能体模式", "核心能力", "执行流程", "执行回放", "应用场景"],
  dashboardNav: "运营面板",
  languageGroupAria: "切换页面语言",
  languageZh: "中文",
  languageEn: "EN",
  hero: {
    eyebrow: "编排 · 执行 · 记忆",
    line1: "从意图到",
    line2: "可观察的执行。",
    lede: "一个入口连接网关、工作节点、检索、记忆与实时决策，把编码、个人助理、研究与自动化任务变成可调度、可观察、可恢复的执行链。",
    secondaryShowcase: "查看真实产品实景",
    secondaryDashboard: "打开运营面板",
    trust1: "一套运行时 · 多种智能体模式",
    trust2: "本地优先 · 集群就绪",
  },
  runtime: {
    aria: "实时运行时状态",
    refreshSyncing: "同步中",
    refresh: "刷新",
    retry: "重试",
    title: "运行时状态",
    gateway: "网关",
    version: "版本",
    tasks: "已观察任务",
    eventStream: "事件流",
    watching: "监听中",
    standby: "待命",
    waiting: "等待连接",
    previewHint: "静态预览：此域名未连接网关，运行时数据来自最近一次成功快照。点击“重试”可重新探测。",
    stalledHint: "网关已停止响应：自动刷新已暂停，卡片上的数据是最后一次成功快照。点击“重试”重新探测。",
    snapshotPrefix: "实时快照 · ",
    pausedNote: "自动刷新已暂停",
    autoRefreshNote: "每 30 秒自动刷新",
    noApiNote: "此主机无实时接口",
    gatewayStatus: {
      waiting: "等待连接", healthy: "正常", ok: "正常", degraded: "降级", unhealthy: "异常",
      offline: "离线", starting: "启动中", unknown: "未知",
    },
  },
  metricsAria: "产品概览指标",
  showcase: {
    kicker: "产品实景 · 真实界面截图",
    line1: "看清每个界面，",
    line2: "再观察它如何思考。",
    aside: "从登录到指挥台，再到实时决策与安全降级：这里全部取自真实运行界面的功能截图。切换右侧画面，或点击任意一张查看全尺寸。",
    metaAria: "截图集元数据",
    metaCountSuffix: " 张功能截图",
    metaReal: "真实运行界面",
    metaZoom: "点击放大查看 ↗",
  },
  tour: {
    chromePath: "产品实景",
    railTitle: "全部截图",
    railCountSuffix: " 张 · 真实界面",
    zoom: "⤢ 点击放大",
    zoomAriaPrefix: "放大查看截图：",
    prevAria: "上一张功能截图",
    nextAria: "下一张功能截图",
    highlightsAria: "功能要点",
    railAria: "全部功能截图",
    railSwitch: "切换画面",
    railHint: "点击画面查看全尺寸",
    lightboxAriaPrefix: "功能截图预览：",
    lightboxCloseAria: "关闭截图预览",
    lightboxClose: "关闭",
  },
  tourScreenshotCopy: {
    "realtime-click": {
      tag: "实时决策 · 定位", title: "双脑实时决策", subtitle: "WebRTC 帧 → Valen 目标定位 → 命令链",
      description: "一条 WebRTC 会话承载音视频与有序数据通道。本地 4 比特量化 Valen 模型在指令后的新帧上判断意图并定位目标，再以帧时间引用写回通过白名单校验的鼠标命令。",
      points: ["边界框 + 像素叠加", "STIME 帧时间引用", "本地推理约 0.7–1.2 秒"],
      alt: "实时决策工作台：点击外观按钮后显示目标边界框、点击落点与 computer.move、computer.click 命令链",
    },
    "realtime-guard": {
      tag: "实时决策 · 安全", title: "安全降级只显示提示", subtitle: "低定位置信度 → 可读提示，绝不产生点击",
      description: "即使意图识别为可执行指令，只要目标定位低于阈值，策略层就不会放行鼠标动作。界面用琥珀色守卫状态明确展示原因、命中框与只读提示。",
      points: ["目标置信度 1%", "确定性不产生点击", "阈值 0.25 / 0.15"],
      alt: "安全降级界面：低置信的近邻目标被标为“守卫 1%”，命令链只包含 computer.label，没有鼠标动作",
    },
    "operator-login": {
      tag: "访问控制 · 登录", title: "操作员登录", subtitle: "用户名 + 密码 → 签名会话 + 网关能力",
      description: "用户名和密码由运营面板接口校验。成功后浏览器获得带有效期的 HMAC 签名会话和独立的网关 gRPC-Web 能力令牌，密码不会写入浏览器存储。",
      points: ["HMAC 签名会话", "默认 12 小时有效", "REST / gRPC 令牌分离"],
      alt: "运营面板操作员登录页：左侧产品介绍，右侧用户名和密码输入框及进入控制台按钮",
    },
    "login-feedback": {
      tag: "访问控制 · 校验", title: "统一登录错误反馈", subtitle: "统一拒绝提示，不枚举账号或字段",
      description: "用户名或密码错误、账号不存在都返回同一句提示；输入防抖与常量时间比较避免泄露匹配长度。错误提示出现后，继续编辑字段会自动收起旧错误。",
      points: ["不区分哪一项错误", "常量时间校验", "失败后仍停留在登录页"],
      alt: "登录失败状态：输入框边框变为警示色，下方显示用户名或密码错误的通用提示",
    },
    "command-center": {
      tag: "指挥中心 · 概览", title: "可观察的执行指挥台", subtitle: "网关健康、任务流、工作节点拓扑与事件日志",
      description: "从主控、调度、并行执行到复核的完整执行链在同屏展开，旁边是任务、工作节点、命令面板与实时事件流；需要深入时可切换到任务、日志和实时决策视图。",
      points: ["实时 DAG 与队列", "WatchTask 事件流", "暂停 / 恢复 / 审批"],
      alt: "操作指挥台概览：网关、调度、工作节点与会话日志组成的执行流程图",
    },
  },
  agentModes: {
    kicker: "一套运行时 · 多种智能体",
    line1: "编码、个人助理，",
    line2: "以及其间的一切。",
    paragraph: "智能体类型描述任务意图，适配器决定执行引擎。团队可以用同一套网关、工作节点、记忆与审计能力承载个人助理、研究、自动化和软件交付。",
    cards: {
      coding: { title: "编码智能体", signal: "仓库 · 工作区 · 验证", detail: "面向软件交付：规划改动、隔离工作区执行、运行测试并汇总可审查的结果。" },
      personal: { title: "个人智能体", signal: "目标 · 写作 · 日常工具", detail: "围绕个人目标组织写作、信息整理与日常工具调用，保留跨会话上下文。" },
      research: { title: "研究智能体", signal: "证据 · 综合 · 不确定性", detail: "检索多来源资料、汇总证据并显式标注不确定性，产出可追溯的研究结论。" },
      automation: { title: "自动化智能体", signal: "工作流 · 工具 · 安全护栏", detail: "把重复流程编排为可观察的自动化工作流，在工具调用前后执行安全护栏。" },
    },
  },
  capabilities: {
    kicker: "产品全景",
    line1: "一套系统，",
    line2: "连接每一层能力。",
    paragraph: "不是单点的编码终端，而是一套可以从个人任务扩展到团队级、分布式执行的通用智能体基础设施。",
    cards: [
      { title: "DAG 任务编排", detail: "把编码、个人、研究或自动化需求拆成依赖清晰的执行图，按波次调度，并支持暂停、恢复和取消。", signal: "规划 → 调度 → 复核", tone: "mint" },
      { title: "能力感知工作节点", detail: "工作节点注册中心根据能力、负载和心跳选择执行者，从本地降级平滑扩展到多节点集群。", signal: "能力 + 负载匹配", tone: "blue" },
      { title: "混合检索 + 分层记忆", detail: "文本、语义与 AST 检索结合分层记忆共享上下文，让工程、个人、研究与自动化智能体都保有连续记忆。", signal: "文本 / 语义 / AST", tone: "violet" },
      { title: "运营面板优先的控制面", detail: "从运营面板提交任务、查看工作节点与执行事件，并控制暂停、恢复和取消。", signal: "运营面板 ↔ 网关", tone: "amber" },
      { title: "事件驱动恢复", detail: "任务状态通过事件广播、检查点与 WatchTask 实时同步；连接中断后仍可继续观察，不会丢失进度。", signal: "事件 + 检查点", tone: "rose" },
      { title: "从本地到集群", detail: "同一套产品可从本地内存降级、Docker 网关扩展到 NATS 与多工作节点部署，按规模渐进演进。", signal: "本地 → 分布式", tone: "teal" },
    ],
    realtime: {
      signal: "WebRTC ↔ Valen-CUA-Preview",
      title: "实时决策工作室",
      detail: "双向音视频与有序 JSON 共享一条全双工会话。本地 4 比特量化 Valen 模型在指令后的新帧上判断意图并定位屏幕目标；定位或意图未过阈值时只返回可读提示，不产生鼠标动作。",
      link: "打开实时决策工作室",
      flowHead: ["观察", "行动"],
      stages: [
        ["帧输入", "H.264 + STIME"],
        ["意图判断", "五类意图选择"],
        ["目标定位", "边界框 + 命中点"],
        ["安全策略", "阈值 + 白名单"],
        ["命令输出", "computer.commands"],
      ],
      flowFootLeft: "全双工 · Opus / H.264 / 数据通道",
      flowFootRight: "本地 GPU · ≤ 1.2 秒",
    },
  },
  systemMap: {
    aria: "UltimateAgents 产品分层",
    kicker: "产品分层",
    headingTail: "层架构，",
    headingEm: "一个执行界面。",
    paragraphPrefix: "层能力对应真实边界：",
    paragraphSuffix: "。",
    routeAria: "产品数据路径",
    route: ["意图", "任务 + DAG", "工作节点", "事件 + 记忆"],
    layers: [
      { label: "交互界面", summary: "入口", title: "运营面板 + 任务服务", route: "意图进入", detail: "从运营面板提交任务并查看结果，通过 TaskService 控制同一个执行图。", tags: ["#/dashboard", "TaskService", "gRPC-Web"], tone: "mint" },
      { label: "控制平面", summary: "控制", title: "Rust 网关", route: "规划 + 协调", detail: "TaskService、WorkerService 和 WatchTask 把任务、能力和事件组织成一个控制面。", tags: ["DAG", "WorkerRegistry", "gRPC-Web"], tone: "blue" },
      { label: "执行平面", summary: "执行", title: "按能力匹配的工作节点", route: "调度 + 执行", detail: "按能力、负载和心跳选择工作节点，在隔离工作区运行 Claude Code、Codex 或 Grok Build。", tags: ["NATS", "sandbox", "multi-worker"], tone: "amber" },
      { label: "知识平面", summary: "上下文", title: "检索 + 记忆", route: "上下文注入", detail: "文本、语义与 AST 检索以及分层记忆，为每个子任务补齐跨仓库上下文。", tags: ["hybrid search", "TiKV", "Qdrant / PG"], tone: "violet" },
      { label: "事件平面", summary: "事件", title: "可回流的状态信号", route: "观察 + 恢复", detail: "任务事件、检查点与结果流回运营面板，执行过程可追踪、可恢复。", tags: ["WatchTask", "checkpoint", "TaskEvent"], tone: "teal" },
    ],
  },
  workflow: {
    kicker: "执行闭环",
    line1: "从请求到结果，",
    line2: "每一步都有迹可循。",
    paragraph: "每一个阶段都有明确的边界和事件：输入不再消失在黑盒里，工作节点也不再是不可见的后台进程。",
    items: [
      { label: "意图", title: "描述要完成的变化", detail: "在运营面板输入自然语言任务。" },
      { label: "规划", title: "构建执行图", detail: "编排器生成带依赖关系的 DAG。" },
      { label: "执行", title: "调度给合适的工作节点", detail: "网关按能力和负载调度工作节点。" },
      { label: "观察", title: "实时同步每次状态变化", detail: "TaskEvent 通过 gRPC-Web 返回。" },
      { label: "恢复", title: "携带上下文继续执行", detail: "记忆、检查点与事件让执行可恢复。" },
    ],
  },
  replay: {
    kicker: "执行回放",
    line1: "每一步，",
    line2: "都由证据重现。",
    paragraph: "首页直接读取最近的工作流执行：逐步播放每一步的执行者、状态、摘要和耗时，不必先进入调试面板。",
    refresh: "刷新回放",
    runsAria: "最近的工作流执行",
    sourceAuth: "需要登录",
    sourceLoading: "正在加载回放",
    sourceLive: "来自事件流",
    sourceFailed: "读取失败",
    sourceOffline: "网关离线",
    authHint: "回放与其它运营面板读取接口使用同一鉴权。登录后可查看真实工作流执行。",
    authLink: "前往运营面板登录 →",
    stepsSuffix: " 步",
    taskFallback: "任务",
    subtaskFallback: "子任务",
    updatedPrefix: "更新于 ",
    offlineHint: "连接网关后，这里会显示最近的工作流执行。静态预览仍可浏览上面的执行循环。",
    loadingHint: "正在读取最近的工作流事件…",
    errorHint: "回放数据暂时不可用。网关可能已恢复，但事件读取失败。",
    retry: "重试",
    emptyHint: "还没有可回放的工作流执行。包含执行步骤的任务完成后，每一步的进度事件会在这里组成时间线。",
    scrubberAria: "回放步骤",
    executorFallback: "执行者",
    stepFallback: "步骤",
    pauseLabel: "❚❚ 暂停",
    playLabel: "▶ 播放",
    prevAria: "上一步",
    nextAria: "下一步",
    resetLabel: "↺ 重置",
    noSummary: "该步骤没有记录摘要。",
    stageEmptyAuth: "登录后可在这里逐步查看真实工作流执行。",
    stageEmptyEmpty: "最近还没有工作流执行可回放。",
    stageEmptyError: "回放数据暂时不可用，稍后重试。",
    stageEmptyOffline: "连接网关后可查看实时工作流回放。",
    noTimestamp: "暂无时间",
    statusFallback: "处理中",
    status: {
      completed: "已完成", running: "运行中", started: "已开始", retrying: "重试中", failed: "失败",
      pending: "等待中", paused: "已暂停", cancelled: "已取消", canceled: "已取消", succeeded: "成功", skipped: "已跳过",
    },
  },
  scenarios: {
    kicker: "应用价值",
    line1: "为提示词背后的真实工作，",
    line2: "提供可靠执行。",
    inlineDashboard: "打开实时面板",
    inlineWorkflow: "查看执行闭环",
    items: [
      { tag: "跨仓改造", title: "跨仓库升级", detail: "同时定位接口、工作节点和测试变更，保留依赖关系并统一汇总结果。", value: "从定位到合并，减少跨仓库往返" },
      { tag: "并行交付", title: "并行交付", detail: "将独立子任务分发给不同能力的工作节点，实时查看波次进度和负载。", value: "提高吞吐，同时保留可观察性" },
      { tag: "稳定运维", title: "故障与调试", detail: "事件、日志和任务状态集中在一个终端里，连接短暂中断也能继续追踪。", value: "失败可定位、可重试、可恢复" },
      { tag: "弹性扩展", title: "从本地到集群", detail: "先用本地降级模式验证流程，再接入 Docker 网关、NATS 和多实例工作节点。", value: "同一产品路径，逐步扩大规模" },
    ],
  },
  finalCta: {
    aria: "打开运营面板",
    kicker: "随时开始",
    line1: "把下一个想法，",
    line2: "变成可追踪的执行。",
  },
  footer: {
    left: "ULTIMATEAGENTS / 产品概览",
    right: "网关驱动 · 运营面板优先 · 工作节点就绪",
    backToTop: "回到顶部",
  },
};

const en: typeof zh = {
  skipLink: "Skip to content",
  navAria: "Primary navigation",
  brandTagline: "general agent runtime",
  navLabels: ["Overview", "Product tour", "Agent modes", "Capabilities", "Execution flow", "Replay", "Use cases"],
  dashboardNav: "Operations dashboard",
  languageGroupAria: "Switch page language",
  languageZh: "中文",
  languageEn: "EN",
  hero: {
    eyebrow: "ORCHESTRATE · EXECUTE · REMEMBER",
    line1: "From intent to",
    line2: "observable execution.",
    lede: "One entry point connects the gateway, workers, search, memory and realtime decisions, turning coding, personal, research and automation tasks into schedulable, observable, recoverable execution chains.",
    secondaryShowcase: "See the product in action",
    secondaryDashboard: "Open operations dashboard",
    trust1: "ONE RUNTIME · MULTIPLE AGENT MODES",
    trust2: "LOCAL-FIRST · CLUSTER-READY",
  },
  runtime: {
    aria: "Live runtime status",
    refreshSyncing: "Syncing",
    refresh: "Refresh",
    retry: "Retry",
    title: "Runtime status",
    gateway: "Gateway",
    version: "Version",
    tasks: "Tasks observed",
    eventStream: "Event stream",
    watching: "Watching",
    standby: "Standby",
    waiting: "Waiting",
    previewHint: "Static preview: this host has no Gateway, so runtime data comes from the last successful snapshot. Click Retry to probe again.",
    stalledHint: "The Gateway stopped answering: auto-refresh is paused and the card shows the last successful snapshot. Click Retry to probe again.",
    snapshotPrefix: "Live snapshot · ",
    pausedNote: "auto refresh paused",
    autoRefreshNote: "auto refresh every 30s",
    noApiNote: "no live API on this host",
    gatewayStatus: {
      waiting: "Waiting", healthy: "Healthy", ok: "Healthy", degraded: "Degraded", unhealthy: "Unhealthy",
      offline: "Offline", starting: "Starting", unknown: "Unknown",
    },
  },
  metricsAria: "Product summary",
  showcase: {
    kicker: "PRODUCT TOUR · REAL SCREENS",
    line1: "See every surface.",
    line2: "Then watch it think.",
    aside: "From sign-in to command center, realtime decisions and guarded fallbacks: every capture here comes from a real running interface. Switch screens on the right, or click any capture to view it full size.",
    metaAria: "Screenshot gallery metadata",
    metaCountSuffix: " feature screenshots",
    metaReal: "REAL INTERFACES",
    metaZoom: "CLICK TO ENLARGE ↗",
  },
  tour: {
    chromePath: "Product tour",
    railTitle: "All screens",
    railCountSuffix: " captures · real interfaces",
    zoom: "⤢ Click to enlarge",
    zoomAriaPrefix: "Enlarge screenshot: ",
    prevAria: "Previous feature screenshot",
    nextAria: "Next feature screenshot",
    highlightsAria: "Feature highlights",
    railAria: "All feature screenshots",
    railSwitch: "Switch screen",
    railHint: "Click a screen to view it full size",
    lightboxAriaPrefix: "Screenshot preview: ",
    lightboxCloseAria: "Close screenshot preview",
    lightboxClose: "Close",
  },
  tourScreenshotCopy: {
    "realtime-click": {
      tag: "REALTIME · GROUND", title: "Dual-brain realtime decision", subtitle: "WebRTC frame → Valen grounding → command chain",
      description: "One WebRTC session carries audio, video and an ordered data channel. A local 4-bit quantized Valen model reads intent from the new frame after an instruction and grounds the on-screen target, then writes allowlisted pointer commands back with frame-time references.",
      points: ["Bounding box + pixel overlay", "STIME frame-time reference", "~0.7–1.2s local inference"],
      alt: "Realtime decision studio: after clicking the Appearance button, the target bounding box, click point and computer.move / computer.click command chain are shown",
    },
    "realtime-guard": {
      tag: "REALTIME · GUARD", title: "Safe fallback shows a label only", subtitle: "Low-confidence grounding → readable label, never a click",
      description: "Even when intent looks executable, the policy layer blocks pointer actions if target grounding falls below threshold. An amber guard state explains why, shows the hit box and emits a display-only label.",
      points: ["1% target confidence", "Never emits a click", "Thresholds 0.25 / 0.15"],
      alt: "Guarded fallback interface: the low-confidence neighboring target is marked GUARD 1%, and the command chain contains only computer.label with no pointer action",
    },
    "operator-login": {
      tag: "ACCESS · LOGIN", title: "Operator sign-in", subtitle: "Username + password → signed session + token",
      description: "The dashboard API verifies the username and password. On success the browser receives an expiring HMAC-signed session and a separate gateway gRPC-Web capability token; the password is never written to browser storage.",
      points: ["HMAC-signed session", "12-hour default lifetime", "Separate REST / gRPC tokens"],
      alt: "Dashboard operator sign-in page: product introduction on the left, username and password fields with an enter-console button on the right",
    },
    "login-feedback": {
      tag: "ACCESS · GUARD", title: "Unified sign-in error feedback", subtitle: "One generic rejection — no account or field enumeration",
      description: "A wrong password and an unknown account return the same message; debounced input and constant-time comparison avoid leaking match length. Editing either field after an error clears the stale message.",
      points: ["No field-specific errors", "Constant-time verification", "Stays on the sign-in page"],
      alt: "Sign-in failure state: input borders turn amber and a generic invalid username-or-password message appears below the form",
    },
    "command-center": {
      tag: "COMMAND CENTER", title: "Observable execution command center", subtitle: "Gateway health, DAG flow, workers and event logs",
      description: "The full chain from lead to dispatch, swarm and review unfolds on one screen, next to tasks, workers, a command palette and the live event stream; switch to tasks, logs or realtime decisions to go deeper.",
      points: ["Live DAG and queues", "WatchTask event stream", "Pause / resume / approval"],
      alt: "Command-center overview: an execution flow map of gateway, dispatch, worker nodes and session log",
    },
  },
  agentModes: {
    kicker: "ONE RUNTIME · MANY AGENTS",
    line1: "Coding, personal,",
    line2: "and everything between.",
    paragraph: "The agent kind describes task intent while the adapter picks the execution engine. One gateway, worker pool, memory and audit surface carries personal assistants, research, automation and software delivery.",
    cards: {
      coding: { title: "Coding agent", signal: "Repository · worktree · verify", detail: "Built for software delivery: plan changes, execute in an isolated worktree, run tests and summarize reviewable results." },
      personal: { title: "Personal agent", signal: "Goals · writing · daily tools", detail: "Organizes writing, information and everyday tool calls around personal goals, keeping context across sessions." },
      research: { title: "Research agent", signal: "Evidence · synthesis · uncertainty", detail: "Retrieves multi-source material, synthesizes evidence and marks uncertainty explicitly for traceable conclusions." },
      automation: { title: "Automation agent", signal: "Workflow · tools · guardrails", detail: "Turns repetitive processes into observable automated workflows with guardrails around tool calls." },
    },
  },
  capabilities: {
    kicker: "THE PRODUCT SURFACE",
    line1: "One system.",
    line2: "Every layer connected.",
    paragraph: "Not a single coding terminal, but general agent infrastructure that grows from personal tasks to team-scale, distributed execution.",
    cards: [
      { title: "DAG task orchestration", detail: "Turn coding, personal, research or automation requests into dependency-clear execution graphs, scheduled in waves with pause, resume and cancel.", signal: "Plan → dispatch → review", tone: "mint" },
      { title: "Capability-aware workers", detail: "A worker registry picks executors by capability, load and heartbeat, scaling smoothly from a local fallback to multi-node clusters.", signal: "Capability + load match", tone: "blue" },
      { title: "Hybrid search + layered memory", detail: "Text, semantic and AST retrieval combine with layered memory so engineering, personal, research and automation agents keep continuous context.", signal: "Text / semantic / AST", tone: "violet" },
      { title: "Dashboard-first control", detail: "Submit tasks, inspect workers and execution events, and pause, resume or cancel from the dashboard.", signal: "Dashboard ↔ Gateway", tone: "amber" },
      { title: "Event-driven recovery", detail: "Task state streams through events, checkpoints and WatchTask; after a disconnect you can keep observing without losing progress.", signal: "Events + checkpoints", tone: "rose" },
      { title: "Local to cluster", detail: "One product grows from local in-memory fallback and a Docker gateway to NATS and multi-worker deployments.", signal: "Local → distributed", tone: "teal" },
    ],
    realtime: {
      signal: "WebRTC ↔ Valen-CUA-Preview",
      title: "Realtime decision studio",
      detail: "Bidirectional media and ordered JSON share one full-duplex session. A local 4-bit quantized Valen model reads intent on the frame after an instruction and grounds screen targets; below the confidence threshold it returns a readable label instead of a pointer action.",
      link: "Open realtime decision studio",
      flowHead: ["OBSERVE", "ACT"],
      stages: [
        ["FRAME", "H.264 + STIME"],
        ["INTENT", "5-way choice"],
        ["GROUND", "Bounding box + point"],
        ["GATE", "Threshold + allowlist"],
        ["COMMIT", "computer.commands"],
      ],
      flowFootLeft: "Full-duplex · Opus / H.264 / data",
      flowFootRight: "Local GPU · ≤ 1.2 s",
    },
  },
  systemMap: {
    aria: "UltimateAgents product layers",
    kicker: "THE PRODUCT MAP",
    headingTail: " layers.",
    headingEm: "One execution surface.",
    paragraphPrefix: " layers map to real boundaries: ",
    paragraphSuffix: ".",
    routeAria: "Product data route",
    route: ["Intent", "Task + DAG", "Worker", "Events + memory"],
    layers: [
      { label: "Web interface", summary: "Web interface", title: "Dashboard + TaskService", route: "intent in", detail: "Submit tasks and view results in the dashboard, controlling the same execution graph through TaskService.", tags: ["#/dashboard", "TaskService", "gRPC-Web"], tone: "mint" },
      { label: "Control plane", summary: "control plane", title: "Rust gateway", route: "plan + coordinate", detail: "TaskService, WorkerService and WatchTask organize tasks, capabilities and events into one control plane.", tags: ["DAG", "WorkerRegistry", "gRPC-Web"], tone: "blue" },
      { label: "Execution plane", summary: "execution plane", title: "Workers that match", route: "dispatch + execute", detail: "Select workers by capability, load and heartbeat to run Claude Code, Codex or Grok Build in isolated worktrees.", tags: ["NATS", "sandbox", "multi-worker"], tone: "amber" },
      { label: "Knowledge plane", summary: "knowledge plane", title: "Search + memory", route: "context attached", detail: "Text, semantic and AST search plus layered memory attach cross-repository context to every subtask.", tags: ["hybrid search", "TiKV", "Qdrant / PG"], tone: "violet" },
      { label: "Event plane", summary: "event plane", title: "Signals that return", route: "observe + recover", detail: "Task events, checkpoints and results flow back to the dashboard so execution stays traceable and recoverable.", tags: ["WatchTask", "checkpoint", "TaskEvent"], tone: "teal" },
    ],
  },
  workflow: {
    kicker: "THE EXECUTION LOOP",
    line1: "A visible path from",
    line2: "request to result.",
    paragraph: "Every stage has explicit boundaries and events: input no longer disappears into a black box, and workers are no longer invisible background processes.",
    items: [
      { label: "Intent", title: "Describe the change", detail: "Enter a natural-language task in the dashboard." },
      { label: "Plan", title: "Build the execution graph", detail: "The orchestrator produces a DAG with explicit dependencies." },
      { label: "Run", title: "Dispatch to the right worker", detail: "The gateway schedules workers by capability and load." },
      { label: "Observe", title: "Stream every state change", detail: "TaskEvent flows back over gRPC-Web." },
      { label: "Recover", title: "Resume with context", detail: "Memory, checkpoints and events make execution recoverable." },
    ],
  },
  replay: {
    kicker: "EXECUTION REPLAY",
    line1: "Every step,",
    line2: "replayed from evidence.",
    paragraph: "The home page reads recent workflow runs directly: play back each step's executor, status, summary and duration without opening the debug panels first.",
    refresh: "Refresh replay",
    runsAria: "Recent workflow runs",
    sourceAuth: "sign-in required",
    sourceLoading: "loading runs",
    sourceLive: "event-derived",
    sourceFailed: "read failed",
    sourceOffline: "gateway offline",
    authHint: "Replay uses the same authentication as the other dashboard read endpoints. Sign in to view real workflow execution.",
    authLink: "Sign in on the operations dashboard →",
    stepsSuffix: " steps",
    taskFallback: "task",
    subtaskFallback: "subtask",
    updatedPrefix: "updated ",
    offlineHint: "Connect a Gateway to see recent workflow runs here. The static preview still shows the execution loop above.",
    loadingHint: "Reading recent workflow events…",
    errorHint: "Replay data is temporarily unavailable. The Gateway may be back, but reading events failed.",
    retry: "Try again",
    emptyHint: "No workflow runs to replay yet. Once a task with steps finishes, its progress events form a timeline here.",
    scrubberAria: "Replay step",
    executorFallback: "executor",
    stepFallback: "step",
    pauseLabel: "❚❚ Pause",
    playLabel: "▶ Play",
    prevAria: "Previous step",
    nextAria: "Next step",
    resetLabel: "↺ Reset",
    noSummary: "No summary was recorded for this step.",
    stageEmptyAuth: "Sign in to inspect real workflow execution step by step here.",
    stageEmptyEmpty: "No recent workflow execution is available to replay yet.",
    stageEmptyError: "Replay data is temporarily unavailable. Try again shortly.",
    stageEmptyOffline: "Connect a Gateway to view live workflow replay.",
    noTimestamp: "no timestamp",
    statusFallback: "processing",
    status: {
      completed: "Completed", running: "Running", started: "Started", retrying: "Retrying", failed: "Failed",
      pending: "Pending", paused: "Paused", cancelled: "Cancelled", canceled: "Cancelled", succeeded: "Succeeded", skipped: "Skipped",
    },
  },
  scenarios: {
    kicker: "WHY IT MATTERS",
    line1: "Designed for the work",
    line2: "behind the prompt.",
    inlineDashboard: "Open live dashboard",
    inlineWorkflow: "See the execution loop",
    items: [
      { tag: "MODERNIZE", title: "Cross-repository upgrades", detail: "Locate interface, worker and test changes together, preserve dependencies and summarize results in one place.", value: "From locating to merging with fewer round trips" },
      { tag: "DELIVER", title: "Parallel delivery", detail: "Fan independent subtasks out to differently capable workers and watch wave progress and load in real time.", value: "More throughput while staying observable" },
      { tag: "RECOVER", title: "Failure and debugging", detail: "Events, logs and task state live in one terminal, so short disconnects do not stop the trace.", value: "Locatable, retryable, recoverable failures" },
      { tag: "SCALE", title: "From local to cluster", detail: "Validate locally in fallback mode first, then attach a Docker gateway, NATS and multi-instance workers.", value: "One product path, growing in steps" },
    ],
  },
  finalCta: {
    aria: "Open operations dashboard",
    kicker: "READY WHEN YOU ARE",
    line1: "Turn the next idea",
    line2: "into a traceable run.",
  },
  footer: {
    left: "ULTIMATEAGENTS / PRODUCT OVERVIEW",
    right: "Gateway-powered · dashboard-first · worker-ready",
    backToTop: "Back to top",
  },
};

export const PRODUCT_PAGE_COPY: Record<ProductLanguage, typeof zh> = { zh, en };

export function systemMapSentence(language: ProductLanguage, summaries: readonly string[]): string {
  if (language === "en") {
    const count = countWordLocal(summaries.length);
    return `${count}${en.systemMap.paragraphPrefix}${joinEnglish(summaries)}${en.systemMap.paragraphSuffix}`;
  }
  return `${chineseCount(summaries.length)}${zh.systemMap.paragraphPrefix}${joinChinese(summaries)}${zh.systemMap.paragraphSuffix}`;
}

export function systemMapLayerCount(language: ProductLanguage, count: number): string {
  return language === "en" ? countWordLocal(count) : chineseCount(count);
}

function countWordLocal(count: number): string {
  const words = ["Zero", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve"];
  if (!Number.isInteger(count) || count < 0) throw new RangeError(`count must be a non-negative integer, got ${count}`);
  return count < words.length ? words[count]! : String(count);
}

function joinEnglish(items: readonly string[]): string {
  const clean = items.map((item) => item.trim()).filter(Boolean);
  if (clean.length <= 1) return clean[0] ?? "";
  if (clean.length === 2) return `${clean[0]} and ${clean[1]}`;
  return `${clean.slice(0, -1).join(", ")} and ${clean[clean.length - 1]}`;
}

export function readStoredProductLanguage(): ProductLanguage {
  try {
    const stored = globalThis.localStorage?.getItem(PRODUCT_LANGUAGE_STORAGE_KEY);
    if (stored === "en" || stored === "zh") return stored;
  } catch {
    /* storage can be unavailable in private mode */
  }
  return "zh";
}

export function persistProductLanguage(language: ProductLanguage): void {
  try {
    globalThis.localStorage?.setItem(PRODUCT_LANGUAGE_STORAGE_KEY, language);
  } catch {
    /* ignore unavailable storage */
  }
}
