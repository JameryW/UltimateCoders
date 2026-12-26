/** Product-level agent families shown in the task composer and product page. */
export const AGENT_MODES = [
  {
    kind: "coding",
    label: "Coding",
    title: "Coding agent",
    tone: "mint",
    detail: "在隔离工作区里规划、编辑、验证并交付代码变更。",
    signal: "repository · worktree · verify",
  },
  {
    kind: "personal",
    label: "Personal",
    title: "Personal agent",
    tone: "violet",
    detail: "围绕个人目标完成思考、整理、写作与日常协作，不默认触碰代码仓库。",
    signal: "goals · writing · daily tools",
  },
  {
    kind: "research",
    label: "Research",
    title: "Research agent",
    tone: "blue",
    detail: "收集、对比和综合证据，明确区分事实、推断与未知项。",
    signal: "evidence · synthesis · uncertainty",
  },
  {
    kind: "automation",
    label: "Automation",
    title: "Automation agent",
    tone: "amber",
    detail: "可靠执行有边界的多步流程，并在高风险副作用前等待确认。",
    signal: "workflow · tools · guardrails",
  },
] as const;

export type AgentKind = (typeof AGENT_MODES)[number]["kind"];
