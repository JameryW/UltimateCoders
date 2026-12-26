# UltimateAgents

[English](README.md) | [简体中文](README.zh-CN.md)

[![Rust CI](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-rust.yml/badge.svg)](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-rust.yml)
[![Python CI](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-python.yml/badge.svg)](https://github.com/JameryW/UltimateAgents/actions/workflows/ci-python.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](#license)

UltimateAgents 是一个通用分布式 Agent 运行时，提供共享分层记忆，以及跨多个仓库的 Text、Semantic、AST 混合检索。同一套控制面同时承载软件交付、个人助理、研究与自动化任务。

**在线预览：** [agents.jameryw.dev](https://agents.jameryw.dev/) · **运营 Dashboard：** [agents.jameryw.dev/#/dashboard](https://agents.jameryw.dev/#/dashboard)。产品首页提供完整中英文切换（默认中文，持久化 `中文 / EN` 开关）、真实功能截图导览、实时运行时卡片与工作流回放；运营 Dashboard 以 `UA` 品牌终端外壳呈现，暗色/亮色主题均可读化监控执行指挥台。

默认 Docker 应用由 Web Dashboard、Rust Gateway、NATS 和 Python Worker 组成。oh-my-pi（OMP）扩展作为可选的本机终端入口，通过 `run-omp.sh` 单独使用。Python Worker/Sandbox 默认使用 [xAI Grok Build](https://github.com/xai-org/grok-build) 编程 Agent（`grok`）执行子任务，也支持 Claude Code、Codex、OpenCode、oh-my-pi、MiMo Code 和本地 harness。Rust 核心负责索引、检索、记忆和调度，并向 Dashboard 和 API 消费者推送实时任务事件。

## 核心特性

- **多种 Agent 模式**：按任务选择 `coding`（默认）、`personal`、`research` 或 `automation`。Agent kind 决定规划方式、默认行为与提示词框架，具体执行仍复用同一套 Gateway、Worker、Memory 和审计链路；Coding 保持向后兼容。
- **DAG 任务编排**：将自然语言任务拆解为可观测节点，依赖完成后即可派发，并持续推送生命周期事件。
- **产品首页和运营 Dashboard**：双语 `/` 页面（默认中文、`中文 / EN` 切换、带 Lightbox 的真实功能截图导览、实时运行时卡片与回放）展示产品能力和执行链；`#/dashboard` 以 `UA` 品牌的终端外壳提供任务、Worker、事件和调度视图，暗色与亮色主题均可读。
- **可选 OMP 扩展**：`run-omp.sh` 在 Docker 应用之外提供本机 `/uc` 命令和 LLM 工具。
- **分布式 Worker**：Worker 通过 `WorkerService` 注册，发布心跳和能力声明，由 Gateway 按能力和负载调度；NATS 负责跨进程子任务分发。
- **Rust 核心**：Engine、Task、Dashboard、Worker 服务统一提供 gRPC/gRPC-Web 接口，支持任务恢复、事件广播和内存 fallback。
- **实时媒体网关 + 决策模型**：Gateway 的 `uc-media` 模块协商 Skydive 形态的 WebRTC 会话（`POST /realtime/sd`，端口 `50052`），承载全双工 Opus 音频、带 STIME 帧时间的 H.264 视频及有序 JSON 数据通道。集成的 `Valen-Team/Valen-CUA-Preview` 决策模型（4-bit NF4，约 3.1 GiB 显存，RTX 4060 笔记本 GPU）从帧中定位点击目标并输出经校验的帧关联命令；Dashboard 的**实时决策工作室**（`#/dashboard/realtime`）提供服务遥测、截图定位叠加、安全降级提示、会话监控与决策历史，详见 [dashboard/README.md](dashboard/README.md) 与 [crates/uc-media/README.md](crates/uc-media/README.md)。
- **跨仓库混合检索**：一次查询可以组合 Text、Semantic 和 AST 检索，覆盖多个已索引 Git 仓库。
- **分层记忆**：短期记忆、长期语义记忆和结构化元数据分别使用 TiKV、Qdrant 和 PostgreSQL；依赖不可用时退回内存模式。
- **推理基础设施**：可选 MetaInfer 后端提供模型移植、Kernel/Runtime 工具和 Trace 分析；固定基准、Oracle 验收、迭代回滚和执行适配图将结果接入共享记忆。
- **灵活部署**：支持本机 OMP、Docker Gateway、Docker Compose 和多 Worker 集群；Worker 可使用 Grok Build、Claude Code、Codex、OpenCode、oh-my-pi、MiMo Code 或本地 harness。

## Agent 模式

Agent kind 表示用户想要的结果，adapter 表示由哪个执行框架完成，两者相互独立：`grok-build`、`claude-code`、`codex` 等仍是底层执行器。

| Agent 类型 | 目标 | 需要代码仓库 | 默认约束 |
| --- | --- | --- | --- |
| `coding` | 规划、修改、验证并交付代码 | 是 | 沿用隔离工作区、测试与合并契约 |
| `personal` | 围绕个人目标进行规划、写作、整理与协作 | 否 | 未经明确要求不修改代码仓库，不执行不可逆操作 |
| `research` | 收集、对比并综合证据 | 否 | 区分事实与推断，明确说明缺失证据 |
| `automation` | 执行有边界的多步工作流与工具动作 | 否 | 对外部可见或破坏性副作用要求确认 |

在 Dashboard 任务输入区可直接选择 Agent 模式；非 Coding 任务可以不填项目 ID。Orchestrator 支持 `submit_task(..., agent_kind="personal")` 或 `agent_config={"agent_kind": "personal"}`，`GET /dashboard/api/agent-kinds` 返回可用模式目录。完整契约、传递顺序与当前边界见 [docs/architecture/agent-modes.md](docs/architecture/agent-modes.md)。

## 产品特性

UltimateAgents 将终端里的 Agent 变成可观测、可调度的执行平台：

| 能力 | 展示内容 | 用户收益 |
| --- | --- | --- |
| 产品首页 | Runtime Surface、执行链和典型场景 | 从一个入口理解产品并进入真实执行路径 |
| 产品分层图 | Command、Control、Execution、Knowledge、Event 五层 | 看清入口、编排、Worker、上下文和结果回流如何连接 |
| Dashboard 交互 | 提交任务、查看状态和实时事件 | 在浏览器中操作并观察执行 |
| DAG 编排 | 规划器构建 DAG，Rust Gateway 派发就绪节点 | 复杂任务可拆解、追踪和恢复 |
| 多种 Agent 模式 | `coding`、`personal`、`research`、`automation` 共享执行与审计 | 用一套运行时同时承载工程任务与日常 Agent 工作 |
| 统一任务状态 | Dashboard 和 gRPC TaskService 使用同一份任务数据 | 状态与执行结果保持一致 |
| 分布式 Worker | 注册、能力声明、心跳和负载感知调度 | 围绕模型和工具能力扩展执行容量 |
| 检索与记忆 | Text + Semantic + AST 检索，以及 TiKV/Qdrant/PostgreSQL 记忆 | 为 Coding、Personal、Research 与 Automation Agent 提供可复用上下文 |
| 推理基础设施 | InfraAgent、MetaInfer 工具、Benchmark/Oracle 和执行适配图 | 依据测量结果验收优化，并保留可复用的工程证据 |
| 可靠部署 | Rust Gateway、NATS、Docker、内存 fallback 和任务事件 | 从本机工作流平滑扩展到 Worker 集群 |

## 快速开始

### 1. 安装依赖

- Rust 1.75+（stable）
- Python 3.9+
- Bun（仅可选 OMP 扩展需要）
- [Grok Build CLI](https://docs.x.ai/build/overview)（默认 Worker 执行器）
- Docker Compose（运行默认应用）

安装 Grok Build，并为默认 Worker 设置 xAI API key：

```bash
curl -fsSL https://x.ai/cli/install.sh | bash
export XAI_API_KEY=your-key
```

### 2. 启动 Docker 应用

```bash
git clone https://github.com/JameryW/UltimateAgents.git
cd UltimateAgents
docker compose -f docker/docker-compose.yml --profile app up --build
```

Compose 启动 Gateway、Dashboard API 和 UI、NATS、存储及 Worker。需要本机 OMP 扩展时，可另行运行 `./run-omp.sh`。

产品入口：

| 入口 | 用途 |
| --- | --- |
| `http://localhost:8081/` | 产品首页：能力总览和执行链 |
| `http://localhost:8081/#/dashboard` | 运营 Dashboard：任务、Worker、事件、调度、检索、文件和指标 |

可选 OMP 命令：

```text
/uc submit <description>    提交任务
/uc status                  查看任务状态
/uc pause <task-id>         暂停任务
/uc resume <task-id>        恢复任务
/uc cancel <task-id>        取消任务
```

### 3. 启动其他模式

```bash
# 分布式集群：NATS + gRPC + 多个 Worker，可选 OMP
./run-cluster.sh --workers 2

# 独立 Gateway：内存 fallback 或外部存储
./run-gateway.sh up

# Gateway + 本地存储容器
./run-gateway.sh up --docker
```

## 技术架构图

系统将任务规划、执行控制、编程执行和推理验收分开。默认 Compose 应用运行 Dashboard UI/API、Rust Gateway、Python 规划协调器、NATS 和可扩展 Worker Pool；本机 OMP 扩展是可选入口。

![UltimateAgents 架构概览：Dashboard 与可选 OMP、Python 规划与 Rust 控制、分布式 Worker、NATS 和共享服务](docs/screenshots/architecture-overview.zh-CN.svg)

[完整概览图](docs/screenshots/architecture-overview.zh-CN.svg) · [手机竖版](docs/screenshots/architecture-overview-mobile.zh-CN.svg) · [通信协议与验收流程](docs/architecture.md#system-architecture)

三列概括交互入口、规划与控制、分布式执行；箭头概括任务流向，虚线边框标明可选集成。架构文档中的详细图展示各组件的通信协议和 UC 的推理验收流程。

默认任务链为 **提交 → 规划 DAG → 派发就绪节点 → 执行 → 上报 → 释放后继节点**。Python 负责规划和领域路由，Rust Gateway 负责任务控制与派发（Compose 设置 `UC_GATEWAY_OWNS_DISPATCH=true`）。节点完成后可以立即释放其后继，无需等待整个 wave。

| 层 | 组件 | 作用 |
| --- | --- | --- |
| Interaction | Web Dashboard、Dashboard API；可选本机 OMP | 提供浏览器 gRPC-Web、REST/SSE 和终端 `/uc` 入口 |
| Planning | Python 协调器；可选 OMP 规划器 | 拆解任务、校验依赖、路由推理任务并保留执行配置 |
| Control plane | Rust Gateway、TaskStore、WorkerRegistry | 管理任务状态、就绪节点派发、能力/项目/版本门禁、放置、控制与恢复 |
| Execution | NATS JetStream、Python Worker、Sandbox/worktree | 投递执行信封，运行编程适配器或推理工作流 |
| Knowledge | Search + Memory | 组合 Text、Semantic、AST 检索，以及 TiKV、Qdrant、PostgreSQL 分层记忆 |
| Acceptance | BenchmarkRunner、Oracle、优化工作流 | 测量固定工作负载，拒绝并回滚候选，保留已验收证据 |
| Observability | 任务事件、WatchTask、Dashboard API/SSE | 提供实时进度、有序持久历史、checkpoint/replay 和指标 |

Durable Runtime 设计以 Graph → Node → Attempt 标识、租约/fencing 和 commit-once 结果为基础。当前 Gateway 仍通过 TaskStore 投影提供任务视图；PostgreSQL Graph 写入及图上的 Attempt 操作需要配置 `UC_DATABASE_URL` 并启用 `UC_GRAPH_SHADOW=on`。默认 Compose 已配置 PostgreSQL 任务持久化和 NATS 事件历史，但未启用 Graph shadow。推理领域的**执行适配图**记录实验来源和证据，与用于调度的执行图是不同对象。

MetaInfer 是外部执行后端：UC 负责已分配 worktree、基准保护、Oracle 策略、取消和验收；GPU 分配及专业生成由服务负责。本地 Ollama 通过兼容的规划/编程适配器提供模型推理，MetaInfer 则提供专业工程工具。组件边界与部署模式见[架构说明](docs/architecture.md)。

## 推理基础设施（MetaInfer）

UltimateAgents 负责全局规划、调度、工作区归属和结果验收。可选的 `InferenceInfraAgent` 将专业执行交给外部 MetaInfer 服务。工具位于 `ultimate_agents.inference`，UC Worker 镜像不需要安装 MetaInfer 源码或 GPU 库。

| 操作 | 执行后端 | 用途 |
| --- | --- | --- |
| `port_model` | MetaInfer `port-model` | 将模型移植到已分配的框架工作区 |
| `optimize_kernel` | MetaInfer `evolve-kernel` | 生成并评估 Kernel 候选实现 |
| `optimize_runtime` | 默认 MetaInfer `gen-infer-framework` | 生成专用 Runtime；优化现有框架需要通过 `upstream_type` 选择合适的服务插件 |
| `analyze_trace` | MetaInfer `sglang-trace-analyze` | 收集运行时分析和证据 |
| `benchmark` | UC `BenchmarkRunner` | 在本机测量固定工作负载，无需 MetaInfer 服务 |

在规划器和参与执行的 Worker 上设置服务地址；使用 Compose 时可写入 `docker/.env`：

```dotenv
UC_METAINFER_URL=http://metainfer-host:8765
UC_METAINFER_REVISION=b3f6505a11ab704ee1cfb68e9c1b2c13c95ac890
UC_METAINFER_BACKEND_ID=metainfer-gpu-a
```

修改工作区的任务需要 `uc-metainfer/1` 合约。[独立部署的容器服务扩展](docs/metainfer-contained-service.md)提供真实容器工作区预检和持久化 cgroup 停止证明，保留固定版本的上游源码。基础镜像仅包含上游 Python 依赖；显式配置 CUDA/Triton 镜像和原生 Ollama profile 后，可在受控容器内验证实际 GPU、运行时和模型身份。默认 CPU 部署的硬件接口返回 503。

Worker 无需 MetaInfer 即可声明本机 `inference_benchmark`。远程任务需要 `inference_infra` 及通过实时插件探测的具体操作能力；心跳会刷新并撤销不可用能力。自动路由要求推理上下文和工程任务意图，显式 Agent 选择优先。

通过 Dashboard 提交 API 或 Python Orchestrator 传入 `agent_config.inference_task`，也可在工作流步骤中选择 `metainfer` 适配器。服务任务需要实际插件参数；优化或本机测量任务还需要 benchmark 配置。自然语言不会自动补出模型路径或 GPU 可用性。可选的 `UC_INFERENCE_TASK_JSON` 为自然语言路由提供默认实验配置。

优化流程先测量基线，再请求候选实现，执行编译、基准和 profiling，通过公共 Oracle 检查正确性、性能及显存/数值误差上限。更好的实现保留，未通过的候选回滚后进入下一轮。使用 `protected_paths` 保护基准脚本；服务在独立工作区生成产物时，通过显式 argv `apply_command` 导入选中的实现。

UC 和 MetaInfer 必须以相同绝对路径访问已分配的真实、独占 Git worktree。PostgreSQL 运行记录持久化远程作业身份、检查点和终态 outbox；提交或停止状态不明时隔离工作区。UC 将已接受代码提交后再合并，交付失败时保留代码。原子清单和经过完整性校验的产物可通过带认证的 Dashboard API 查询。详见[可靠性验证报告](docs/metainfer-reliability-verification.md)。

验证快照（2026-09-30）：生产 Docker 应用已在本地运行，并验证了真实 Ollama 分布式编码、通过固定 Oracle 的 GPU 对话基准、存储、任务控制和恢复。外部 MetaInfer 优化服务尚未配置。实际证据、复现命令和限制见[本地部署验证报告](docs/local-deployment-verification.md)。

验证更新（2026-10-09）：固定版本的 MetaInfer 上游服务已在本地 WSL 启动，页面和插件发现正常；UC 合约接口返回 404，修改工作区的任务仍被门禁阻止。真实 NATS 到 HTTP SSE 实测中，3 个客户端各接收 300 个事件，持续流最大延迟 6.394ms、突发流最大延迟 55.712ms，均无丢失或重复。这是本机传输结果，不包含浏览器渲染和跨主机延迟。详见[实时链路与 MetaInfer 验证报告](docs/live-feedback-and-metainfer-verification.md)。

验证更新（2026-10-11）：独立服务扩展已通过真实 Podman 隔离、脱离父进程的写入恢复、HTTP 任务创建/取消及跨 UID 工作区预检；越界读取宿主机状态文件会被拒绝。完整 MetaInfer/GPU 优化、Oracle 验收和制品交付仍未完成。

验证更新（2026-10-12）：显式 Ollama GPU profile 已通过真实 CUDA/Triton 计算、原生编码工具、独立代码断言、写入期间的缓存恢复和 HTTP GPU 部署检查。完整优化及跨主机制品验收仍未完成。配置方式见[部署说明](docs/metainfer-contained-service.md)。

完整任务示例、实时 schema 要求、基准输出、Oracle 策略及部署/取消边界见[推理基础设施指南](docs/inference-infra.md)。

## 产品预览

**在线预览：** [https://agents.jameryw.dev/](https://agents.jameryw.dev/) · **运营 Dashboard：** [https://agents.jameryw.dev/#/dashboard](https://agents.jameryw.dev/#/dashboard)。旧域名 `uc.jameryw.dev` 会以 308 永久重定向到规范域名 `agents.jameryw.dev`，并保留路径、查询参数与请求方法。

产品首页（`/`）是连接“理解运行时”与“操作运行时”的中英文双语响应式入口；运营 Dashboard（`#/dashboard`）是实时监控与任务控制面。

### 产品首页

![UltimateAgents 产品首页：可交互的真实功能截图导览](docs/screenshots/product-overview-tour.png)

- **实时运行时状态**：运行时卡片先探测 Dashboard API，再建立 gRPC-Web WatchTask 流，展示 Gateway 健康度、版本、已观察任务、事件流状态与快照时间；静态托管时不会虚报实时连接。
- **真实产品实景导览**：首页展示五张来自真实运行界面的截图：实时点击定位、安全降级提示、操作员登录、统一登录错误反馈和执行指挥台。大图舞台与右侧「全部截图」导轨同步；箭头和导轨都能切换画面，点击舞台打开全尺寸 Lightbox（`←`/`→` 切换、`Esc` 关闭，并支持焦点锁定与恢复）。
- **完整产品叙事**：四种 Agent 模式（编码、个人助理、研究、自动化）、六张能力卡片与实时决策工作室卡片、五层系统架构图、执行闭环、真实工作流回放时间线、四类应用场景和收尾行动入口。
- **中英文切换**：默认中文；顶部 `中文 / EN` 开关会切换整个产品页的全部文字（含截图标题、说明、运行时与回放状态）。选择持久化在 `localStorage`（`uc_product_language`），同步更新页面标题与 `<html lang>`；中文使用无衬线字体栈，英文恢复原版 Georgia 衬线标题。开关固定在可滚动导航之外，平板和手机上也始终可见。
- **可读性与响应式布局**：主容器 1240px，说明正文 11.5–16px，操作按钮 46px 高；桌面截图导轨宽 372px，在 `≤1120px` 折叠为横向滚动的缩略图条；Hero 在 `1040px` 以下切换为单列。卡片、架构图、工作流、回放与 CTA 按新字号重新配比，中英文共用同一套响应式布局约束。
- **首页工作流回放**：通过 `GET /dashboard/api/workflows/replays` 从持久化的 `subtask_progress` 步骤事件重建最近执行，可直接拖动、播放和暂停，无需先打开运营面板；该端点与其它 Dashboard REST 读取接口共用鉴权，JetStream 历史不可用时回退到内存事件日志。

本地开发预览：`http://127.0.0.1:5173/`（Vite）或 `http://localhost:8081/`（Docker Compose）。生产环境：`https://agents.jameryw.dev/`。

### 运营 Dashboard

![UltimateAgents 运营 Dashboard：优化后的执行指挥台概览](docs/screenshots/dashboard-overview.png)

执行指挥台集中展示 Gateway 健康状态、调度与队列、Worker 并行执行、失败模式与会话日志，并提供可收藏、刷新可恢复的深链接视图：`#/dashboard/tasks`、`#/dashboard/workers`、`#/dashboard/search`、`#/dashboard/memory`、`#/dashboard/logs`、`#/dashboard/inference`、`#/dashboard/realtime`。

运营外壳针对暗色与亮色主题都做了可读性优化：60px 顶栏使用 `UA` 品牌标识与 12.5px 视图标签（窄桌面下标签轨道可平滑滚动）；共享面板、侧栏、底栏字号提升至 11.5–15px，命令栏 13.5px；命令栏与顾问侧栏加宽，指挥中心看板最大宽度 1320px，卡片主标题 18px，顾问列宽 300px，在 `1600×1000` 视口中完整呈现。任务输入区采用双列网格与 40px 控件（`1340px` 以下自动单列），Worker 空状态更大更清晰，实时决策工作室的遥测与决策微字号从 7–10px 提升到 11–12px。检索、记忆、日志、推理实验、待办、审批与效果收据统一采用 12px 圆角卡片、19px 标题、34–42px 主要控件和居中的虚线空状态。顶栏在所有屏幕尺寸都提供明确的 `暗色 / 亮色` 分段开关；首次访问始终默认暗色，不受系统配色影响，选择会持久化到 `uc_dashboard_theme`。平板与手机保留原有紧凑触控外壳，同时获得可读字号、圆角卡片、更大的触控控件与自动换行的提示栏。

![优化后的运营 Dashboard（亮色主题）](docs/screenshots/dashboard-overview-light.png)

### 登录鉴权与默认账号

任务变更默认失败关闭：未配置任何密钥时，Dashboard API 会以 `503` 拒绝 submit / pause / resume / flush / reconcile / scheduler-trigger 请求，而不是接受匿名任务；读取端点仍可用于监控。

浏览器使用**用户名 + 密码**登录。显式配置 `DASHBOARD_USERNAME` 与 `DASHBOARD_PASSWORD` 来设置操作员账号；完整部署 Gateway 时还应设置供 gRPC-Web 与媒体路由使用的共享 `UC_DASHBOARD_TOKEN`：

| 变量 | 作用 |
| --- | --- |
| `DASHBOARD_USERNAME` | 单操作员登录用户名；未设置时默认 `admin`（也接受 `UC_DASHBOARD_USERNAME`）。 |
| `DASHBOARD_PASSWORD` | 登录密码及 Dashboard 本地旧版 Bearer 密钥；为空时登录密码回退到 `UC_DASHBOARD_TOKEN`，使仅配置 token 的部署仍可用用户名 `admin` 登录。 |
| `DASHBOARD_SESSION_TTL_SECONDS` | 浏览器签名会话有效期，默认 `43200` 秒（12 小时），限制在 5 分钟至 7 天。 |
| `DASHBOARD_SESSION_SECRET` | 可选的会话 HMAC 专用密钥；未设置时使用登录密码派生。 |
| `UC_DASHBOARD_TOKEN` | 共享 token：保护 Rust Gateway / 治理 / 媒体路由，并仅在登录成功后作为 gRPC-Web 能力令牌交给浏览器。 |
| `UC_WORKER_TOKEN` | 可选的 `WorkerService` 注册与心跳专用 Bearer；未设置时回退到 `UC_DASHBOARD_TOKEN`。 |

**默认登录：** 用户名默认为 `admin`；仓库中**没有硬编码密码**——设置了 `DASHBOARD_PASSWORD` 时使用它，否则使用部署的 `UC_DASHBOARD_TOKEN` 作为回退密码；两者都未配置时登录入口保持关闭。本地预览实例使用其自己的 `DASHBOARD_PASSWORD`，请勿在生产复用。生产环境 `agents.jameryw.dev` 目前沿用已有的 `UC_DASHBOARD_TOKEN` 作为回退密码，配置独立 `DASHBOARD_PASSWORD` 后即可切换。

`POST /dashboard/api/auth/login` 以常量时间校验用户名和密码（错误统一返回通用提示），签发带过期时间的 HMAC-SHA256 `ucs1.…` 会话令牌，并在已配置时返回 Gateway 能力令牌。浏览器将签名会话保存在 `uc_dashboard_token`，将 Gateway bearer 保存在 `uc_gateway_token`；Dashboard REST/SSE 使用前者，gRPC-Web 使用后者。密码不会写入浏览器存储或会话令牌；退出登录会清除两者，修改用户名、密码或签名密钥会使已签发会话失效。`GET /dashboard/api/auth/status` 告知前端是否需要登录及当前凭证是否有效。

无状态客户端继续兼容：可将 `DASHBOARD_PASSWORD` / `UC_DASHBOARD_TOKEN` 作为 `Authorization: Bearer <secret>` 或 `?token=<secret>` 提交（SSE 与下载路由使用查询参数形式）。仅保存 `uc_dashboard_token` 的旧版浏览器会话在过期或主动退出前仍然有效。旧版优先级保持不变：Dashboard 本地 Bearer 鉴权中 `DASHBOARD_PASSWORD` 优先于 `UC_DASHBOARD_TOKEN`。

localhost **不会**被隐式信任：仅为单用户本地部署设置 `UC_DASHBOARD_TRUST_LOCALHOST=1`；携带 `X-Forwarded-For`、`X-Real-IP`、`Forwarded` 或 `X-Forwarded-Host` 的请求不会绕过鉴权。`UC_DASHBOARD_ALLOW_OPEN_MUTATIONS=1` 是明确不安全的开发逃生口，绝不要用在可被访问的主机上。

浏览器通过 **gRPC-Web** 提交任务并驱动命令中心（例如 `/ultimate_coders.TaskService/SubmitTask`），该链路不经过 Python Dashboard。Rust Gateway 对浏览器/治理服务强制校验 `UC_DASHBOARD_TOKEN`，对 `WorkerService` 校验 `UC_WORKER_TOKEN`（或回退到 dashboard token）；随附的 Compose 配置会把这些凭据传给 Gateway 与 Worker，并默认将 CORS 限制到本地 Dashboard 来源，而不是开放开发模式。

> **线协议兼容说明：** 品牌更名为 UltimateAgents 后，Python 发行包与导入路径为 `ultimate-agents` / `ultimate_agents`，但 protobuf 包名与 gRPC-Web URL 前缀仍有意保留为 `ultimate_coders`（例如 `/ultimate_coders.TaskService/SubmitTask` 以及下方 nginx location），以兼容已部署的 Rust Gateway。不要在未同步重建并滚动升级 Gateway 的情况下重命名该线协议命名空间。

公网主机上请把 `UC_CORS_ORIGINS` 限制为真实 Dashboard 来源，并在前端保留反向代理：

```nginx
# http { ... } — 旧版本 nginx 需要此 map
map $http_authorization $uc_dashboard_authorized {
    default 0;
    "Bearer <secret>" 1;
}

location /ultimate_coders. {
    if ($uc_dashboard_authorized = 0) { return 401; }
    proxy_pass http://127.0.0.1:15051;
    # 保留现有反向代理 headers 与超时配置
}
```

不要把 Gateway 或 NATS 端口直接暴露到公网：Worker 注册与子任务传输面向可信网络，远程 Worker 应使用 SSH 隧道或私有网络。

### 实时媒体网关与实时决策工作室

Rust Gateway 还在 `UC_MEDIA_ADDR`（默认 `[::]:50052`，由 Gateway Compose 文件映射）提供实时媒体端点。`POST /realtime/sd` 接收 `session.type = "skydive"` 的 SDP offer 与 `transport.type = "webrtc"`，返回 HTTP 201、会话 ID 与 SDP answer。随后一条 WebRTC 对等连接会双向承载音频、视频和有序 JSON 数据通道。默认的确定性 `LoopbackAgent` 让本地验证无需额外依赖；需要真实决策时启动本地 Valen-CUA-Preview 服务并设置 `UC_MEDIA_AGENT=decision`：

```powershell
# 终端 1：在 http://127.0.0.1:8088 加载 Valen-CUA-Preview（4-bit NF4，约 3.1 GiB 显存）
pwsh scripts/run-decision-service.ps1 -Port 8088 -Quantization 4bit

# 终端 2：将决策模型接入实时媒体会话的 Gateway
$env:UC_MEDIA_AGENT = "decision"
$env:UC_MEDIA_DECISION_URL = "http://127.0.0.1:8088/v1/decide"
cargo run -p uc-grpc-server
```

决策 Agent 会缓冲一个以 IDR 为锚点、包含 SPS/PPS 的 H.264 GOP，结合输入指令异步调用本地模型，将返回动作收敛到安全的 `computer.move` / `computer.click` / `computer.label` 白名单，并通过 `SessionCore` 以精确帧时间戳注入命令。点击类指令必须包含明确的点击/轻触/选择语义、可执行意图且定位置信度 ≥ 0.25；其它指令只生成展示用提示。在本项目的 RTX 4060 8 GB 笔记本 GPU 上，模型预热后的决策耗时约为 0.7–1.2 秒；模型选择、HTTP 契约与安全细节见 [crates/uc-media/README.md](crates/uc-media/README.md)。

运营 Dashboard 在 `#/dashboard/realtime` 提供**实时决策工作室**（也可按 `R`）：集成 Gateway/模型实时遥测、用于检查 bbox/点击点的截图叠加层、预设及中英文自定义指令、琥珀色 `computer.label` 安全降级提示、活跃 WebRTC 会话监控和最近决策历史。Vite 应用调用同源 `GET /dashboard/api/realtime/overview`、`GET /dashboard/api/realtime/sessions` 与 `POST /dashboard/api/realtime/decide`，由 Dashboard API 桥接到两个本地服务；任一服务离线时，工作室会明确显示离线并禁用示例决策，绝不伪造数据。详见 [dashboard/README.md](dashboard/README.md)。

设置 `UC_DASHBOARD_TOKEN` 后，`/realtime/sd`、`/realtime/sessions`、`/realtime/sessions/{id}` 及会话关闭路由需要 `Authorization: Bearer <token>`；`/realtime/health` 保持开放以供探测。NAT 穿透可配置 `UC_MEDIA_ICE_SERVERS`（及可选 `UC_MEDIA_ICE_USERNAME` / `UC_MEDIA_ICE_CREDENTIAL`）；设置 `UC_MEDIA_DISABLED=true` 可关闭该监听。协议细节、限制与部署说明见 [crates/uc-media/README.md](crates/uc-media/README.md)。

### 产品能力

![UltimateAgents 产品首页：Agent 模式、核心能力与系统架构](docs/screenshots/product-overview-capabilities.png)

产品页依次展示 DAG 任务编排、能力感知 Worker、混合检索与分层记忆、运营面板优先的控制面、事件驱动恢复、从本地到集群的部署路径以及实时决策工作室，随后以五层架构图串联 Web 入口、控制平面、执行平面、知识平面和事件平面。

### 产品场景

![UltimateAgents 产品首页：真实工作场景与收尾 CTA](docs/screenshots/product-overview-scenarios.png)

UltimateAgents 面向跨仓库升级、并行交付、故障与调试、从本地到集群四类场景，核心收益是上下文可复用、执行可观测、容量可扩展；同时提供可深链接的运营视图与跨主机 ScaleWorkers dry-run。

## 运行时与架构细节

产品 Dashboard（Vite + React）在 Docker 应用中的默认地址是 `http://localhost:8081/`，开发模式为 `http://localhost:5173/`。根路由是产品首页，`/dashboard` 或 `#/dashboard` 提供运营与任务界面。

完整架构说明见 [docs/architecture.md](docs/architecture.md)。运行时可以分为五层：

| 层 | 职责 | 主要接口 |
| --- | --- | --- |
| Command | Dashboard UI/API 和可选本机 OMP | gRPC-Web、REST/SSE、`/uc` |
| Control | 规划协调器与 Rust 任务生命周期、就绪节点调度和持久化 | Orchestrator、TaskService、TaskStore、执行信封 |
| Execution | 能力感知 Worker、编程适配器和可选推理工作流 | WorkerService、NATS JetStream、Sandbox/worktree、MetaInfer HTTP |
| Knowledge | 仓库索引、混合检索和分层记忆 | Text、Semantic、AST、TiKV、Qdrant、PostgreSQL |
| Events | 实时进度、恢复和监控更新 | TaskEvent、有序 EventStore、checkpoint/replay、SSE、WatchTask |

### 实时事件流

1. 规划协调器发布完整 DAG/配置快照，Worker 通过 NATS 发布部分结果和进度；部分上报不能覆盖父任务控制状态或执行配置。
2. Gateway 在同一 TaskStore 锁内应用状态变更并记录事件，通过广播通道提供 `WatchTask`；Dashboard API 独立消费 NATS，提供 SSE 和指标。
3. EventStore 按记录顺序持久化事件。checkpoint/recovery 等待此前写入完成，再回放完整历史；写入失败会成为恢复错误。
4. Compose 使用 `UC_EVENT_BACKEND=nats` 提供持久 JetStream 历史。内存事件后端与 checkpoint 快照缓存是临时数据；持久事件历史支持重启后回放。

### OMP 扩展内部结构

UC Orchestrator 扩展（`packages/uc-orchestrator`）是可选的本机终端界面。它负责规划，也可 claim 未分配节点并在本机执行；任务控制和执行顺序通过 Rust Gateway 管理：

| 组件 | 文件 | 作用 |
| --- | --- | --- |
| **Extension entry** | `extension.ts` | 注册 `/uc` 命令、快捷键和消息渲染器，并连接事件与 UI |
| **Orchestrator** | `orchestrator.ts` | 规划/校验 DAG → 上报 Gateway → claim/执行/上报 → 观察完成 |
| **Scheduler** | `scheduler.ts` | DAG 校验、文件冲突辅助和 CircuitBreaker |
| **GrpcBridge** | `grpc-bridge.ts` | TaskService gRPC 客户端，负责提交、监听和控制信号 |
| **MemoryBridge** | `memory-bridge.ts` | LLM 工具 `uc_memory`，负责记忆读写、搜索和删除 |
| **TaskBridge** | `task-bridge.ts` | LLM 工具 `uc_task`，负责任务提交、取消、暂停、恢复和状态查询 |
| **IndexBridge** | `index-bridge.ts` | LLM 工具 `uc_index`，负责仓库索引管理 |
| **FileBridge** | `file-bridge.ts` | LLM 工具 `uc_file`，负责目录和文件读取 |
| **WorkerBridge** | `worker-bridge.ts` | LLM 工具 `uc_worker`，负责 Worker 查询、扩缩容和注销 |
| **TaskStore** | `task-store.ts` | 本地 JSON UI 投影缓存，从 Rust 任务状态刷新 |
| **ControlSignals** | `control-signal-subscriber.ts` | 接收外部暂停、恢复和取消信号的 gRPC 流 |
| **Events** | `events.ts` | 解耦编排逻辑与 UI 的类型化事件发射器 |

Agent 定义提示词（`agents/decomposer.md`、`supervisor.md`、`worker.md`）负责配置任务拆解、子任务审查和代码生成角色。

### 本地 fallback（无 NATS）

存储 fallback 与执行 fallback 有不同契约。Gateway 可以使用内存存储提供 API，但这并不提供编程执行器。Executor selector 仅允许配置了本地 handler 的 `read_only`/`local_safe` 节点本地执行；编程节点需要具备相应能力的执行器，传输或容量不可用时保持排队。可选 OMP claim loop 可以在本机执行已认领节点并向 Gateway 上报。没有规划器或执行器的独立 Gateway 不会自动拆解并完成编程任务。

### NATS Worker

同一个 Python 模块提供两种部署角色：

| Compose 服务 | 模式 | 职责 |
| --- | --- | --- |
| `nats-worker` | 默认协调器模式 | 订阅 `uc.task.submit`，调用 Orchestrator 规划/领域路由并发布完整任务快照；Compose 将派发交给 Rust |
| `worker` | `--mode worker` | 通过 WorkerService 注册/心跳，消费 JetStream 执行信封，运行 Worker/Sandbox 适配器并发布部分结果/事件 |

Worker 仅声明可用能力，并携带与 Gateway 对齐的契约版本。版本不匹配会被拒绝；能力、项目范围或当前版本的可用容量不足时，节点保持 Pending。规划模型配置与编程适配器选择相互独立。

Worker 默认执行 `grok -p ... --output-format streaming-json`。如果部署需要兼容适配器，可设置 `UC_CODING_AGENT=claude-code` 或 `UC_CODING_AGENT=codex`。

### 多 Worker 分布式执行

多个 Worker 进程执行同一 DAG 中相互独立的就绪节点：

- **持久投递**：Gateway 创建 `UC_SUBTASKS` JetStream 流，消费者确认 Attempt 并支持重投递。投递本身不保证 exactly-once；执行信封包含 Graph/Node/Attempt ID、幂等键、Worker epoch 和契约版本。
- **放置策略**：能力、项目范围和契约版本是硬门禁。默认 affinity 优先考虑近期文件重叠；可选 `UC_PLACEMENT_POLICY=capacity` 按负载/容量排序合格的专属 Worker，共享投递保留为 overflow。
- **Attempt 安全**：启用的 PostgreSQL Graph 路径认领/续租、fence 过期 Attempt，并只提交一次终态结果；迟到结果不能覆盖已提交的完成事实。
- **冲突处理**：文件重叠提示减少碰撞；可选外部 Git 模式使用隔离 worktree 和合并时仲裁，图上的 merge barrier 由 Rust 签发 fenced 授权。
- **事件驱动调度**：已接受结果经 Gateway 释放后继节点；暂停/恢复/取消遵循同一控制权威。显式 review 需要启用 `review` 能力的 Worker 和结构化裁决；共享 overflow 不保证严格独立投递。

### 仓库结构

| 路径 | 用途 |
| --- | --- |
| `crates/` | Rust 核心、Engine API、gRPC 服务和 PyO3 绑定 |
| `packages/uc-orchestrator/` | OMP 扩展、DAG 编排、UC 工具和终端 UI |
| `python/ultimate_agents/` | Python Engine facade、Worker/Sandbox、检索、记忆和 FastAPI Dashboard |
| `python/ultimate_agents/inference/` | MetaInfer 适配器、InfraAgent 路由、基准、Oracle、优化工作流及执行适配图 |
| `dashboard/` | Vite + React 产品首页和运营 Dashboard |
| `docker/` | Gateway、Worker、存储和 compose 配置 |
| `tests/python/` | Python 单元测试 |
| `run-omp.sh`、`run-cluster.sh`、`run-gateway.sh` | 本机、集群和独立部署入口 |

## 构建

### Rust

```bash
cargo check                    # 检查所有 crate 编译
cargo test                     # 运行测试（内存 fallback）
cargo test --features storage  # 使用真实存储后端运行测试
cargo test --features indexing # 启用 AST 索引运行测试
cargo clippy --workspace       # 代码检查
cargo fmt --all -- --check     # 格式检查
```

`uc-grpc-server` 网关默认启用调度器运行时，因此标准启动脚本和
Docker 构建会实际执行 `uc.scheduler.yaml` 中声明的 cron/一次性任务。
底层 `uc-engine` 库仍保持 scheduler feature 可选，供不需要运行时调度的
调用方使用。

### Python

```bash
python -m pip install -e ".[test]"
pytest tests/python/ -v
```

### UC Orchestrator

```bash
# 启动 OMP + UC 扩展（默认启动 gRPC server）
./run-omp.sh

# 跳过 gRPC server
./run-omp.sh --no-server

# 首次运行前构建 Python 包
./run-omp.sh --build

# 独立模式：Gateway 运行在容器中
./run-omp.sh --standalone
./run-omp.sh --standalone --docker

# 启动分布式集群
./run-cluster.sh
./run-cluster.sh --standalone --workers 2
```

### 独立 Gateway（容器化）

```bash
./run-gateway.sh up
./run-gateway.sh up --docker
./run-gateway.sh status
./run-gateway.sh logs
./run-gateway.sh down [--docker]

# 外部存储：空值表示使用内存 fallback
# UC_TIKV_PD_ENDPOINTS=pd.example:2379 UC_QDRANT_URL=http://qdrant.example:6334 \
#   UC_PG_URL=postgresql://u:p@pg.example:5432/uc UC_NATS_URL=nats://nats.example:4222 \
#   ./run-gateway.sh up
```

### Docker Compose（存储后端）

```bash
# 构建并启动完整本地应用（包含 React Dashboard UI）
docker compose -f docker/docker-compose.yml --profile app up --build
# React UI：http://localhost:8081
# Dashboard API：http://localhost:8080/dashboard/

docker compose -f docker/docker-compose.yml up -d
docker compose -f docker/docker-compose.yml down
docker compose -f docker/docker-compose.yml down -v
```

### 分布式 Worker 与外部 Git 部署

Worker 可以在容器中运行，并从外部 Git remote（GitHub/GitLab）同步代码，让 remote 成为多主机之间的统一事实来源。该功能默认关闭；未设置 `UC_REPO_URL` 时使用传统本地 workspace 模式。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `UC_REPO_URL` | _(empty)_ | 外部 Git remote；为空表示本地模式 |
| `UC_REPO_BASE_BRANCH` | `main` | Worker 分支的基线，arbiter 合并到此分支 |
| `UC_GIT_TOKEN` | _(empty)_ | 通过 `GIT_ASKPASS` 注入的 PAT，不写入 URL 或参数 |
| `UC_GIT_FETCH_ON_ACQUIRE` | `true` | 每次获取 worktree 前执行 `git fetch` |
| `UC_GIT_PUSH_ON_RELEASE` | `false` | release 时推送 `uc/subtask/<id>` 分支 |
| `UC_GIT_MERGE_ARBITRATE` | _(env)_ | 启用 MergeArbiter，将子任务分支合并并推送到 `origin/main` |

执行流程：

1. Worker 首次启动时将 `UC_REPO_URL` clone 到持久卷。
2. 每个子任务在从 `origin/<base_branch>` 创建的 git worktree 中执行。
3. release 时推送 `uc/subtask/<id>`，Worker 不直接修改 `main`。
4. Orchestrator 的 MergeArbiter 将子任务分支合并到 `origin/main` 并推送 `main`。

`DistributedConflictDetector` 只是进程内调度提示，不是分布式锁。跨 Worker 的权威冲突点在 Git merge-time（`MergeArbiter`）。`docker compose --scale worker=N` 只扩展同一主机上的 Worker；跨主机部署需要 Docker Swarm、远程 Docker context 或按主机部署 Gateway。

### DeepSeek 沙箱环境（dsec）

`dsec` 是一个具名沙箱环境，编码 agent 为官方 DeepSeek Harness（`dsh --profile headless`，worker 镜像已预装）。它与其他 agent 共用同一套插件注册表沙箱层——`dsec` 只是用环境名来选择它（`UC_CODING_AGENT=dsec`；`deepseek-harness` 是同一 adapter 的规范名，两者等价）。

```bash
cp docker/.env.dsec.example docker/.env   # 然后填入 DEEPSEEK_API_KEY
./run-dsec.sh doctor                      # 启动诊断，不调用 API
./run-dsec.sh up                          # 启动全栈，所有 worker 使用 dsh
# Dashboard: http://localhost:8081/dashboard
```

嵌入使用（不走 Docker）：

```python
from ultimate_agents.agent.sandbox_dsec import dsec_sandbox_config, preflight_dsec
from ultimate_agents.agent.sandbox import SandboxManager

ok, message = preflight_dsec()   # 未就绪时返回 (False, "<修复建议>")
manager = SandboxManager(dsec_sandbox_config(project_path="/repo"))
output = await manager.execute("修复 main.rs 中失败的测试")
```

`python -m ultimate_agents.agent.sandbox_dsec [--check] [--json]` 打印与 doctor 相同的环境报告。凭证经沙箱的 deny-by-default 环境白名单流入（`DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL` 会到达 agent，主机密钥不会）。完整参考、排障与测试映射见 [docs/dsec-sandbox.md](docs/dsec-sandbox.md)。

### Hy-Memory 认知记忆后端

[Hy-Memory](https://github.com/Tencent-Hunyuan/Hy-Memory)（腾讯混元，Apache-2.0，PyPI：`hy-memory`）是**认知记忆后端**：它从编码 Agent 的工具调用轨迹中自动抽取事实与可复用经验，并在 `coding` 场景下维护一条**代码版本演化链**（diff chain）——“最终保留了哪个实现”这类问题可以跨会话回答。它**不是编码 Agent**（`UC_CODING_AGENT` 没有它的取值），任何 Agent 都可以使用。它与仓库既有的 `ultimate_agents.memory` 层互补而非重复：那一层存放 Agent **显式写入**的内容，Hy-Memory 从轨迹**自动抽取**并附加版本链。

```bash
pip install "hy-memory==2.0.2"    # 可选依赖；未安装时所有入口优雅降级
```

配置（OpenAI 兼容端点；官方推荐 DeepSeek + DashScope 组合）：

```bash
export MEMORY_LLM_API_KEY="sk-..."       # 必填（或 OPENAI_API_KEY）
export MEMORY_LLM_BASE_URL="https://api.deepseek.com"
export MEMORY_LLM_MODEL="deepseek-chat"

export MEMORY_EMBEDDER_API_KEY="sk-..."
export MEMORY_EMBEDDER_BASE_URL="https://dashscope.aliyuncs.com/compatible-mode/v1"
export MEMORY_EMBEDDER_MODEL="text-embedding-v3"

export MEMORY_MODE="pro"                 # lite / pro / ultra
export MEMORY_DATA_DIR="/data/hy-memory"
```

进程内使用：

```python
from ultimate_agents.agent.hy_memory import CodingMemory

mem = CodingMemory(user_id="jameryw",
                   workspace_id="github.com/JameryW/UltimateAgents",
                   branch="feat/hy-memory")
mem.remember(messages)                   # {"success": True, "fact_ids": [...], ...}
hits = mem.recall("search 超时最终用的哪个实现？")   # 永不抛异常
mem.close()
```

`python -m ultimate_agents.agent.hy_memory --check [--json]` 打印启动报告（包安装、版本底线、端点存在性、客户端构造并关闭——无 API 费用；JSON 输出中密钥脱敏）。

Docker 部署时合并 override，为每个服务转发 `MEMORY_*` 并在 `hymemory_data` 命名卷中持久化记忆。它**不钉任何 Agent**，因此可与 dsec 环境叠加（DeepSeek 同时充当记忆后端的 LLM 提供方）：

```bash
cp docker/.env.hymemory.example docker/.env   # 然后填入两个 key
docker compose \
  -f docker/docker-compose.yml \
  -f docker/docker-compose.hymemory.yml \
  --profile app up --build
```

SDK 安装后，沙箱 MCP server 还会暴露 `recall_coding_memory` / `remember_coding_memory` 两个工具（`mcp` 与 `hy-memory` 包均可导入时才注册）。`MEMORY_*` 变量经与 `UC_*` 同一套 deny-by-default 白名单到达 agent 子进程。完整参考、排障表与测试映射见 [docs/hy-memory.md](docs/hy-memory.md)。

## CI

共有十二套独立工作流，其中十一套面向 `main` 的推送与 PR 运行，`metainfer-release-gate.yml` 仅手动触发。除 `ci-scripts.yml` 与手动门禁外都是路径过滤的 —— 只有列出的路径发生变化才会运行；工作流文件本身是权威来源：

| 工作流 | 触发路径 | 检查内容 |
| --- | --- | --- |
| **Rust CI**（`ci-rust.yml`） | `crates/**`、`Cargo.toml`、`Cargo.lock`、`docker/docker-compose.yml` | check、clippy、fmt，3 组 feature 测试，postgres 集成测试 |
| **Python CI**（`ci-python.yml`） | `python/**`、`tests/**`、`pyproject.toml`、`dashboard/**`、`crates/uc-python/**`、`crates/uc-types/**`、`crates/uc-engine/**`、`crates/uc-grpc/**`、`Cargo.toml`、`Cargo.lock` | ruff lint、dashboard 构建、pytest（Python 3.9 + 3.12） |
| **Dashboard CI**（`ci-dashboard.yml`） | `dashboard/**`、`crates/uc-grpc/proto/**`、`packages/uc-orchestrator/**`、`buf.gen.yaml`、`buf.yaml` | typecheck、build、`node test`（lib + SSR 渲染） |
| **TypeScript CI**（`ci-typescript.yml`） | `packages/uc-orchestrator/**`、`vendor/oh-my-pi/packages/mnemopi/**`、`vendor/oh-my-pi/packages/coding-agent/**` | 每个包的 `bun test` |
| **Scripts CI**（`ci-scripts.yml`） | *（无 paths 过滤）* | spec-refs、tasks-refs、ruff lint |
| **Trellis CI**（`ci-trellis.yml`） | `.trellis/scripts/**`、`tests/python/test_task_finish_fallback.py`、`tests/python/test_archive_repoints_refs.py` | framework-scripts 测试 |
| **Journal CI**（`ci-journal.yml`） | `.trellis/workspace/**`、`.trellis/scripts/add_session.py`、`scripts/check-journal-ledger.py`、`tests/python/test_check_journal_ledger.py` | journal ledger 检查与测试 |
| **Codex Issue-Flow CI**（`ci-codex-flow.yml`） | `.agents/skills/**`、`AGENTS.md`、`docs/agents/domain.md`、`docs/agents/issue-tracker.md`、`docs/agents/mattpocock-skills.md`、`docs/agents/triage-labels.md`、`docs/workflows/codex-issue-flow.md`、`scripts/check-codex-issue-flow.py` | issue 工作流接线校验 |
| **README CI Table CI**（`ci-readme-ci-table.yml`） | `README.md`、`README.zh-CN.md`、`.github/workflows/**`、`scripts/check-readme-ci-table.py`、`tests/python/test_check_readme_ci_table.py` | 把本表与 workflow YAML 对账 |
| **Workflow Inputs CI**（`ci-workflow-inputs.yml`） | `.github/workflows/**`、`scripts/check-workflow-inputs.py`、`tests/python/test_check_workflow_inputs.py` | 校验 workflow 的 `run:` 步点名的每个文件都被它的 `paths` 覆盖 |
| **Docs Numeric Pins CI**（`ci-docs-numeric-pins.yml`） | `README.md`、`README.zh-CN.md`、`docs/numeric-pins.yaml`、`docs/live-feedback-and-metainfer-verification.md`、`scripts/check-docs-numeric-pins.py`、`tests/python/test_check_docs_numeric_pins.py`、`.github/workflows/**` | 文档数字 pin 漂移与未登记 README uplift `%` 硬失败 |
| **MetaInfer Release Gate**（`metainfer-release-gate.yml`） | *（无 paths 过滤；仅手动触发）* | 固定版本 MetaInfer 合约、共享工作区预检与 GPU 身份证据门禁 |

上述带路径过滤的工作流都会让自己的 YAML 文件命中 `paths`（直接列出，或经 `.github/workflows/**`），因此改动工作流本身会重新触发它；所有工作流都支持手动触发。PostgreSQL 集成测试在每个 PR 上运行；存储集成测试只在推送到 `main` 或手动触发时运行，并需要 Docker Compose 基础设施。

## 配置

配置通过环境变量加载，开发时不需要配置文件：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `UC_ENGINE_MODE` | `local` | Engine 模式：`local`（PyO3 FFI）或 `grpc`（远程） |
| `UC_GRPC_ADDR` | `[::]:50051` | gRPC server 监听地址 |
| `UC_GRPC_ENDPOINT` | - | gRPC endpoint，grpc 模式必填 |
| `UC_TIKV_PD_ENDPOINTS` | `127.0.0.1:2379` | TiKV PD 地址，逗号分隔 |
| `UC_QDRANT_URL` | `http://127.0.0.1:6333` | Qdrant REST API 地址 |
| `UC_QDRANT_API_KEY` | - | 可选的 Qdrant API key |
| `UC_POSTGRES_URL` | `postgresql://localhost:5432/ultimateagents` | PostgreSQL 连接 URL |
| `UC_NATS_URL` | `nats://127.0.0.1:4222` | NATS server URL |
| `UC_PROJECT_PATH` | - | Sandbox 执行时的项目路径 |
| `UC_CODING_AGENT` | `grok-build` | Worker coding agent：`grok-build`/`grok`、`claude-code`、`codex`、`opencode`、`oh-my-pi`/`omp`、`mimo-code`/`mimo`、`deepseek-harness` 或 `local-harness` |
| `UC_METAINFER_URL` | 空 | 可选外部 MetaInfer 服务，启用推理能力声明和自动领域路由 |
| `UC_INFERENCE_TASK_JSON` | 空 | JSON `agent_config`，为推理实验和自然语言路由提供默认配置 |
| `UC_INFERENCE_ARTIFACT_DIR` | 已分配仓库旁的 `.uc-inference-artifacts` | 本机实验产物根目录；Compose 使用持久卷中的 `/artifacts/inference` |
| `UC_DATABASE_URL` | PostgreSQL in Compose | Gateway、协调器、Worker 和 API 共用的运行记录数据库 |
| `UC_RUNTIME_STATE_DIR` | `.uc/runtime` | 无数据库 URL 时的本机 SQLite；应位于候选工作区之外 |
| `UC_METAINFER_MAX_CONCURRENCY` | `1` | 同一后端的共享并发作业上限 |
| `UC_METAINFER_TASK_TYPES` | Default plugins | 操作名到服务插件 ID 的 JSON 映射；探测与执行共用 |
| `XAI_API_KEY` | - | 默认 Grok Build Worker 使用的 xAI API key |
| `ANTHROPIC_API_KEY` | - | Claude Code 使用的 Anthropic API key |
| `OPENAI_API_KEY` | - | Codex 使用的 OpenAI API key |
| `UC_CODEX_OPENROUTER` | `false` | 启用 Codex CLI 的 OpenRouter provider（需同时设置 `UC_CODING_AGENT=codex`） |
| `UC_OPENROUTER_MODEL` | `stealth/ox-alpha` | opt-in Codex provider 使用的 OpenRouter 模型 slug |
| `UC_CODEX_WEB_SEARCH` | `disabled` | Codex 原生 web-search 模式；`stealth/ox-alpha` 会拒绝该 OpenAI 专属工具，应保持禁用 |
| `UC_OPENROUTER_REASONING_EFFORT` | `low` | Codex 推理强度；`stealth/ox-alpha` 要求启用 reasoning |
| `OPENROUTER_API_KEY` | - | opt-in Codex provider 使用的 OpenRouter API key |
| `MEMORY_LLM_API_KEY` | - | Hy-Memory 认知记忆后端的抽取 LLM key（缺失时回退 `OPENAI_API_KEY`） |
| `MEMORY_LLM_BASE_URL` | - | Hy-Memory 的 OpenAI 兼容 LLM 端点（推荐 DeepSeek） |
| `MEMORY_LLM_MODEL` | - | Hy-Memory 事实/经验抽取的模型名 |
| `MEMORY_EMBEDDER_API_KEY` | - | Hy-Memory 向量化 key（缺失时回退 `OPENAI_API_KEY`） |
| `MEMORY_EMBEDDER_BASE_URL` | - | Hy-Memory 的 OpenAI 兼容 Embedder 端点 |
| `MEMORY_EMBEDDER_MODEL` | - | Hy-Memory 向量化模型名 |
| `MEMORY_EMBEDDING_DIMS` | - | Hy-Memory 向量维度（需与 Embedder 模型匹配） |
| `MEMORY_MODE` | `pro` | Hy-Memory 模式：`lite`（仅原文向量化）/ `pro`（抽取 + reconcile）/ `ultra`（强制开图） |
| `MEMORY_DATA_DIR` | - | Hy-Memory 本地存储根目录；Compose 将 `/data/hy-memory` 挂到持久卷 |
| `MEMORY_ENABLE_GRAPH` | - | `pro` 模式下可选开启关系图（`ultra` 强制开启） |
| `MEMORY_LOG_LEVEL` | - | Hy-Memory SDK 日志级别；`--json` doctor 路径默认设为 `ERROR` 以保 stdout 纯净 |
| `UC_MEMORY_USER_ID` | `default` | MCP 工具的 Hy-Memory 一级隔离坐标 |
| `UC_MEMORY_WORKSPACE` | - | MCP 工具的 Hy-Memory 仓库坐标 |
| `UC_MEMORY_BRANCH` | - | MCP 工具的 Hy-Memory 分支坐标 |
| `UC_SANDBOX_ENV_EXTRA` | - | 额外透传给 agent 子进程的环境变量，逗号分隔（`*` 后缀 = 前缀匹配）。agent 子进程采用 deny-by-default 白名单——仅基础系统变量、`UC_*`、`MEMORY_*`（hy-memory 后端）、代理变量与上表所列各 agent 凭据会从宿主环境继承。用该变量放宽白名单，启动时会记录日志。 |

Docker Compose 默认凭据：

| 服务 | Host | Port | 用户 | 密码 |
| --- | --- | --- | --- | --- |
| PostgreSQL | localhost | 5432 | `ultimate_agents` | `ultimate_agents` |
| Qdrant REST | localhost | 6333 | - | - |
| Qdrant gRPC | localhost | 6334 | - | - |
| TiKV PD | localhost | 2379 | - | - |
| NATS | localhost | 4222 | - | - |
| NATS Monitor | localhost | 8222 | - | - |

## 开发

### 运行测试

```bash
# Rust 单元测试（不需要存储）
cargo test --no-default-features

# 启用索引功能
cargo test --features indexing

# 使用真实存储（需要 Docker Compose）
cargo test --features storage

# Python 测试——maturin 构建后端会在安装时编译 Rust 扩展，
# 这一条命令即可：
python -m pip install -e ".[test]"
pytest tests/python/ -v

# UC Orchestrator 测试
cd packages/uc-orchestrator && npx tsc --noEmit
```

可编辑安装需要 Rust 工具链（`cargo`）、`protobuf-compiler`
（`sudo apt-get install -y protobuf-compiler`）与 `patchelf`（maturin 会把
libssl/libcrypto 捆绑到扩展旁）。CI 走的是不安装项目的等价路径：先显式装好
运行时依赖、在 venv 中构建扩展，再 `PYTHONPATH=python pytest tests/python/ -v`
——不安装项目、直接对源码树跑测试时也用这个方式。

#### 集成测试（opt-in）

标记为 `@pytest.mark.integration` 的测试在不传 `--integration` 时一律跳过。
它们依赖真实基础设施；CI 的 "Live NATS dispatch tests" 步骤跑的正是其中
真实 broker 部分：

```bash
# 对真实 JetStream broker 跑 8 个派发/去重测试
nats-server -js -sd /tmp/nats-js -p 4222 -m 8222 &
PYTHONPATH=python pytest tests/python/test_nats_live_dispatch.py \
    tests/python/test_nats_dedup_integration.py --integration

# PostgreSQL 冷启动 + 并发记录（自动建库/删库；需项目安装，自带 psycopg[pool]）
docker run -d --name uc-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgres:16
UC_RUNTIME_TEST_PG_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres \
    PYTHONPATH=python pytest tests/python/test_runtime_state.py --integration

# 全栈终态 outbox 持久化：Rust Gateway + NATS + PostgreSQL
UC_NATS_URL=nats://127.0.0.1:4222 \
UC_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/uc_gateway_test \
UC_TASK_BACKEND=postgres ./target/debug/uc-grpc-server &
UC_RUNTIME_TEST_NATS_URL=nats://127.0.0.1:4222 \
UC_RUNTIME_TEST_GATEWAY_DB=postgresql://postgres:postgres@127.0.0.1:5432/uc_gateway_test \
    PYTHONPATH=python pytest tests/python/test_inference_runtime_live.py --integration
```

`test_runtime_state.py` 中另有 2 个测试额外按 `sys.platform == "win32"`
门控——Windows 文件共享冲突语义在 Linux 上不存在，因此只在 Windows 上执行。

### Lint

```bash
# Rust
cargo clippy --workspace -- -D warnings
cargo fmt --all -- --check

# Python
ruff check python/ tests/ scripts/

# UC Orchestrator
cd packages/uc-orchestrator && npx tsc --noEmit
```

## License

MIT
