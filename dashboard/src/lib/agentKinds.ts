/** Product-level agent families shown in the task composer and product page. */
export const AGENT_MODES = [
  {
    kind: "coding",
    label: "Coding",
    title: "编码智能体",
    tone: "mint",
    detail: "在隔离工作区里规划、编辑、验证并交付代码变更。",
    signal: "仓库 · 工作区 · 验证",
  },
  {
    kind: "personal",
    label: "Personal",
    title: "个人智能体",
    tone: "violet",
    detail: "围绕个人目标完成思考、整理、写作与日常协作，不默认触碰代码仓库。",
    signal: "目标 · 写作 · 日常工具",
  },
  {
    kind: "research",
    label: "Research",
    title: "研究智能体",
    tone: "blue",
    detail: "收集、对比和综合证据，明确区分事实、推断与未知项。",
    signal: "证据 · 综合 · 不确定性",
  },
  {
    kind: "automation",
    label: "Automation",
    title: "自动化智能体",
    tone: "amber",
    detail: "可靠执行有边界的多步流程，并在高风险副作用前等待确认。",
    signal: "工作流 · 工具 · 安全护栏",
  },
] as const;

export type AgentKind = (typeof AGENT_MODES)[number]["kind"];
