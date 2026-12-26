/** Curated real product screenshots shown on the product overview.
 *
 * Every full-size image and its rail thumbnail live under
 * `dashboard/public/showcase` as optimized WebP assets. The captures come from
 * the actual Dashboard surfaces (realtime studio, login flow, command center)
 * and are intentionally kept in one data module so the page renders all of
 * them without hand-written markup or hard-coded counts.
 */

export type ShowcaseTone = "mint" | "blue" | "amber" | "violet" | "rose" | "teal";

export interface ProductScreenshot {
  id: string;
  tag: string;
  tone: ShowcaseTone;
  title: string;
  subtitle: string;
  description: string;
  points: readonly string[];
  src: string;
  thumb: string;
  alt: string;
}

export const PRODUCT_SCREENSHOTS: readonly ProductScreenshot[] = [
  {
    id: "realtime-click",
    tag: "实时决策 · 定位",
    tone: "mint",
    title: "双脑实时决策",
    subtitle: "WebRTC 帧 → Valen 目标定位 → 命令链",
    description:
      "一条 WebRTC 会话承载音视频与有序数据通道。本地 4 比特量化 Valen 模型在指令后的新帧上判断意图并定位目标，再以帧时间引用写回通过白名单校验的鼠标命令。",
    points: ["边界框 + 像素叠加", "STIME 帧时间引用", "本地推理约 0.7–1.2 秒"],
    src: "/showcase/realtime-decision-studio.webp",
    thumb: "/showcase/realtime-decision-studio-thumb.webp",
    alt: "实时决策工作台：点击外观按钮后显示目标边界框、点击落点与 computer.move、computer.click 命令链",
  },
  {
    id: "realtime-guard",
    tag: "实时决策 · 安全",
    tone: "amber",
    title: "安全降级只显示提示",
    subtitle: "低定位置信度 → 可读提示，绝不产生点击",
    description:
      "即使意图识别为可执行指令，只要目标定位低于阈值，策略层就不会放行鼠标动作。界面用琥珀色守卫状态明确展示原因、命中框与只读提示。",
    points: ["目标置信度 1%", "确定性不产生点击", "阈值 0.25 / 0.15"],
    src: "/showcase/realtime-decision-studio-guard.webp",
    thumb: "/showcase/realtime-decision-studio-guard-thumb.webp",
    alt: "安全降级界面：低置信的近邻目标被标为“守卫 1%”，命令链只包含 computer.label，没有鼠标动作",
  },
  {
    id: "operator-login",
    tag: "访问控制 · 登录",
    tone: "blue",
    title: "操作员登录",
    subtitle: "用户名 + 密码 → 签名会话 + 网关能力",
    description:
      "用户名和密码由运营面板接口校验。成功后浏览器获得带有效期的 HMAC 签名会话和独立的网关 gRPC-Web 能力令牌，密码不会写入浏览器存储。",
    points: ["HMAC 签名会话", "默认 12 小时有效", "REST / gRPC 令牌分离"],
    src: "/showcase/dashboard-login.webp",
    thumb: "/showcase/dashboard-login-thumb.webp",
    alt: "运营面板操作员登录页：左侧产品介绍，右侧用户名和密码输入框及进入控制台按钮",
  },
  {
    id: "login-feedback",
    tag: "访问控制 · 校验",
    tone: "rose",
    title: "统一登录错误反馈",
    subtitle: "统一拒绝提示，不枚举账号或字段",
    description:
      "用户名或密码错误、账号不存在都返回同一句提示；输入防抖与常量时间比较避免泄露匹配长度。错误提示出现后，继续编辑字段会自动收起旧错误。",
    points: ["不区分哪一项错误", "常量时间校验", "失败后仍停留在登录页"],
    src: "/showcase/dashboard-login-error.webp",
    thumb: "/showcase/dashboard-login-error-thumb.webp",
    alt: "登录失败状态：输入框边框变为警示色，下方显示用户名或密码错误的通用提示",
  },
  {
    id: "command-center",
    tag: "指挥中心 · 概览",
    tone: "violet",
    title: "可观察的执行指挥台",
    subtitle: "网关健康、任务流、工作节点拓扑与事件日志",
    description:
      "从主控、调度、并行执行到复核的完整执行链在同屏展开，旁边是任务、工作节点、命令面板与实时事件流；需要深入时可切换到任务、日志和实时决策视图。",
    points: ["实时 DAG 与队列", "WatchTask 事件流", "暂停 / 恢复 / 审批"],
    src: "/showcase/dashboard-overview.webp",
    thumb: "/showcase/dashboard-overview-thumb.webp",
    alt: "操作指挥台概览：网关、调度、工作节点与会话日志组成的执行流程图",
  },
] as const;

/** Move through the showcase with wrap-around (used by arrows and the lightbox). */
export function wrapShowcaseIndex(index: number, direction: number): number {
  const total = PRODUCT_SCREENSHOTS.length;
  if (total === 0) return 0;
  return ((index + direction) % total + total) % total;
}
