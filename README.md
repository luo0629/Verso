<a id="top"></a>

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/verso-hero-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="assets/verso-hero-light.svg" />
  <img src="assets/verso-hero-light.svg" alt="Verso — 面向 AI 漫剧与视觉叙事的多智能体创作平台" width="100%" />
</picture>

<br /><br />

<p>
  <strong>面向 AI 漫剧与视觉叙事的多智能体创作平台</strong><br />
  <sub>让故事创作成为可审核、可追踪、可恢复的生产流水线，而不是一组彼此独立的模型调用。</sub>
</p>

<p>
  <a href="pi-harness/package.json"><img src="https://img.shields.io/badge/%CF%80_Pi_Harness-1.6.1-292b24?style=flat&labelColor=d6f64c&color=292b24" alt="Pi Harness 1.6.1" /></a>
  <a href="pi-harness/package.json"><img src="https://img.shields.io/badge/pi--ai-Streaming-292b24?style=flat&labelColor=d6f64c&color=4d7c0f" alt="pi-ai Streaming" /></a>
  <a href="backend/app/mcp/README.md"><img src="https://img.shields.io/badge/MCP-Streamable_HTTP-292b24?style=flat&labelColor=292b24&color=4d7c0f" alt="Streamable HTTP MCP" /></a>
  <a href="backend/pyproject.toml"><img src="https://img.shields.io/badge/Python-3.12+-292b24?style=flat&logo=python&logoColor=d6f64c&labelColor=292b24&color=3f4437" alt="Python 3.12+" /></a>
  <a href="backend/pyproject.toml"><img src="https://img.shields.io/badge/FastAPI-0.156+-292b24?style=flat&logo=fastapi&logoColor=d6f64c&labelColor=292b24&color=3f4437" alt="FastAPI" /></a>
  <a href="fronted/package.json"><img src="https://img.shields.io/badge/Next.js-16-292b24?style=flat&logo=nextdotjs&logoColor=fdfdf9&labelColor=292b24&color=3f4437" alt="Next.js 16" /></a>
  <a href="compose.yaml"><img src="https://img.shields.io/badge/PostgreSQL-17-292b24?style=flat&logo=postgresql&logoColor=d6f64c&labelColor=292b24&color=3f4437" alt="PostgreSQL 17" /></a>
  <a href="compose.yaml"><img src="https://img.shields.io/badge/Docker-Compose-292b24?style=flat&logo=docker&logoColor=d6f64c&labelColor=292b24&color=3f4437" alt="Docker Compose" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-292b24?style=flat&labelColor=292b24&color=686b60" alt="MIT License" /></a>
</p>

<p>
  <a href="#为什么是-verso"><strong>设计理念</strong></a> &nbsp;·&nbsp;
  <a href="#核心能力"><strong>核心能力</strong></a> &nbsp;·&nbsp;
  <a href="#端到端创作流水线"><strong>创作流水线</strong></a> &nbsp;·&nbsp;
  <a href="#系统架构与技术栈"><strong>系统架构</strong></a> &nbsp;·&nbsp;
  <a href="#快速开始"><strong>快速开始</strong></a> &nbsp;·&nbsp;
  <a href="#账号模型服务配置"><strong>模型配置</strong></a> &nbsp;·&nbsp;
  <a href="#本地开发与验证"><strong>本地开发</strong></a> &nbsp;·&nbsp;
  <a href="#安全存储与运维参考"><strong>运维与安全</strong></a>
</p>

</div>

---

## 为什么是 Verso？

**Verso** 面向个人创作者、小型漫剧工作室与 AI 内容制作团队，打通从 **故事灵感 → 剧本 → 分镜 → 视觉资产 → 镜头媒体 → 配音字幕 → 成片导出** 的完整创作链路。

在这里，创作者掌握叙事方向与关键审核决策；基于 **π Pi（`pi-agent-core` + `pi-ai`）** 二次开发的独立 TypeScript **Pi Multi-Agent Harness** 承载 5 个专业创作 Agent、单一来源 Skills 与 4 个生命周期 Extensions，支持实时剧组活动流与中途 `Steering` 插话纠偏；Python 无头领域后端统一负责不可变版本持久化、Streamable HTTP MCP 工具治理、精确依赖追踪与异步媒体生产。

| 设计原则 | 工程落地 |
| :--- | :--- |
| **内容优先，而非聊天优先** | 剧本、分镜、镜头与视觉资产作为独立不可变版本持久化，不依赖聊天记录保存业务事实。 |
| **模型负责创作，代码负责执行** | Agent 输出全部经过 Pydantic 合同校验；状态迁移、审核门禁、并发调度与版本一致性由服务端强约束。 |
| **人工审核内建于流程** | Python 工作流状态机负责暂停与恢复，审核严格绑定精确内容版本与运行修订号。 |
| **显式能力声明，解耦供应商** | 业务与前端不按供应商或模型名硬编码能力，协议差异集中在适配层，能力由显式合同声明。 |
| **历史不可篡改，依赖可追溯** | 数据库触发器保护已保存内容与来源证据，不可变依赖清单支持确定性失效传播与影响分析。 |

---

## 核心能力

<table>
  <tr>
    <td width="50%" valign="top">
      <p><img src="assets/icons/canvas.svg" width="40" height="40" alt="贴纸画布" /></p>
      <strong>贴纸画布与多角色协作</strong>
      <p>基于 Next.js 16、React 19、shadcn/ui 与 React Flow 打造的轻盈故事拼贴画布，支持节点拖拽、服务端视角保存、真实版本连线与列表视图切换。</p>
      <sub><code>JWT 可撤销会话</code> · <code>Owner / Editor / Viewer</code> · <code>URL 状态恢复</code></sub>
    </td>
    <td width="50%" valign="top">
      <p><img src="assets/icons/agents.svg" width="40" height="40" alt="全链路多智能体" /></p>
      <strong>全链路 Pi 多智能体创作与实时 Steering</strong>
      <p>基于 <code>pi-harness</code> 封装制片、编剧、导演、美术指导与连续性审查 5 个专业 Agent Package 与 11 份单一来源 Skills，通过 4 个 Pi Extensions 实现上下文去重、分层字段守卫、结构化局部自纠与运行中实时流式观测 / 中途插话指导。</p>
      <sub><code>π Pi Harness</code> · <code>pi-ai 流式</code> · <code>实时剧组流 &amp; Steering</code></sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <p><img src="assets/icons/visual-bible.svg" width="40" height="40" alt="视觉资产库与 Visual Bible" /></p>
      <strong>视觉资产库与 Visual Bible</strong>
      <p>统一管理角色、场景、道具与风格四类目录，提供独立修订号、乐观锁保护、归档恢复与引用反查；支持不可变原图审核、人工选用及逐字段版本化的 Visual Bible 规范。</p>
      <sub><code>四类资产目录</code> · <code>Owner CAS 锁</code> · <code>不可变原图候选</code></sub>
    </td>
    <td width="50%" valign="top">
      <p><img src="assets/icons/multimodal.svg" width="40" height="40" alt="多模态生产与成片交付" /></p>
      <strong>多模态生产与成片交付</strong>
      <p>按账号独立管理文字、图片、视频、语音四类模型服务与音色目录发现；打通镜头媒体生成、配音合成、字幕与时间轴编排、单图预览及真实 FFmpeg MP4 渲染交付。</p>
      <sub><code>Text · Image · Video · Speech</code> · <code>时间轴编排</code> · <code>FFmpeg MP4</code></sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <p><img src="assets/icons/lineage.svg" width="40" height="40" alt="精确依赖与有限任务上下文" /></p>
      <strong>精确依赖与有限任务上下文</strong>
      <p>通过不可变依赖清单（<code>DependencyManifest</code>）实现确定性失效传播与上游变更影响分析；启动事务冻结 <code>context/1</code> 有限上下文，支持 <code>context-trace/1</code> 全链路追溯。</p>
      <sub><code>DependencyManifest</code> · <code>context/1</code> · <code>按轮次追加证据</code></sub>
    </td>
    <td width="50%" valign="top">
      <p><img src="assets/icons/reliability.svg" width="40" height="40" alt="持久化保护与高可靠调度" /></p>
      <strong>持久化保护与高可靠调度</strong>
      <p>PostgreSQL 与 SQLite 均内置不可变触发器防止覆写历史版本。HMAC 签名控制面、Outbox、执行租约与心跳驱动 6 类独立 Celery 队列，支持死信显式重放、网关回执与熔断及 Linux Landlock + seccomp 隔离。</p>
      <sub><code>6 独立 Celery 队列</code> · <code>Outbox &amp; 租约</code> · <code>Landlock + seccomp</code></sub>
    </td>
  </tr>
</table>

---

## 端到端创作流水线

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/pipeline-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="assets/pipeline-light.svg" />
  <img src="assets/pipeline-light.svg" alt="Verso 端到端创作流程与人工审核门禁" width="100%" />
</picture>

> [!NOTE]
> 剧本、分镜及视觉资产候选均设有独立审核门禁；工作流生成内容必须通过对应版本绑定的审核后才能进入下游，确保每次创作迭代都可追溯、可回溯、不漂移。

---

## 系统架构与技术栈

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg" />
  <img src="assets/architecture-light.svg" alt="Verso 系统技术架构图" width="100%" />
</picture>

<br />

| 层级 | 核心技术与组件 |
| :--- | :--- |
| **Pi 多智能体运行时** | `pi-harness`（TypeScript / Node 24） · `@earendil-works/pi-agent-core` · `@earendil-works/pi-ai` · 5 Agent Packages · 11 Skills · 4 Extensions |
| **前端与交互画布** | `Next.js 16` · `React 19` · `TypeScript` · `Tailwind CSS v4` · `shadcn/ui (Radix)` · `React Flow` · SSE 实时活动流 & Steering |
| **无头领域后端与 MCP** | `Python 3.12+` · `FastAPI 0.156+` · Streamable HTTP MCP · HMAC 控制面 · 确定性审核状态机 · `SQLAlchemy 2` · `Alembic` · `PostgreSQL 17` · `Redis 7.4` |
| **异步调度与媒体隔离** | `Celery 5.5 (6 独立队列)` · `MinIO / S3 (版本化)` · `FFmpeg` · `Linux Landlock + seccomp` · `Docker Compose` |

> 独立的 [pi-harness](pi-harness/README.md) 通过 5 个智能体包（`producer`、`screenwriter`、`director`、`art_director`、`continuity_reviewer`）与 4 个原生 Extensions（`context-budget`、`authority-guard`、`deterministic-repair`、`orchestration-hitl`）驱动全部文本与多模态推理，直接经 `pi-ai` 流式访问模型。Python 无头后端负责不可变版本库、审批状态机、媒体工厂与持久化，通过签名控制面 `/internal/harness/*` 和 [Streamable HTTP MCP](backend/app/mcp/README.md)（`/internal/mcp`）暴露受控能力。SQLite 仅用于单进程开发与测试。

工作台通过同源 `GET /api/v1/runs/{runId}/agent-stream` 查看实时角色、工具与 Token 用量。可写用户通过 `POST /api/v1/runs/{runId}/steer` 发送指导，202 表示已排队。活动流只展示连接期间的元数据，项目和运行的 `events/stream` 由 Redis 唤醒，断线后按 `Last-Event-ID` 从数据库补读。多实例部署需将指导路由到持有活动运行的实例。

---

## 快速开始

### 环境要求

- **容器一键启动（推荐）**：Docker 与 Docker Compose
- **本地源码开发**：Python `>=3.12,<3.14`、[uv](https://docs.astral.sh/uv/)、Node.js `24`

### 使用 Docker Compose 一键启动

在仓库根目录执行：

```bash
# macOS / Linux
cp .env.example .env
docker compose up --build -d
```

```powershell
# Windows PowerShell
Copy-Item ".env.example" ".env"
docker compose up --build -d
```

> [!TIP]
> 若仓库中已存在 `.env`，请保留原文件并参考 [.env.example](.env.example) 调整配置。首次启动会自动执行 Alembic 业务表迁移与私有 MinIO 桶初始化。

### 服务入口

| 服务 | 默认地址 | 说明 |
| :--- | :--- | :--- |
| **Web 创作产品** | [http://localhost:8080](http://localhost:8080) | 首次访问直接注册账号即可进入创作画布（Nginx 同源代理前端、API、文件网关与 Pi 活动流/Steering） |
| **FastAPI / Swagger** | [http://localhost:8000/docs](http://localhost:8000/docs) | 交互式 OpenAPI 合同与接口文档 |
| **Pi Harness（内网）** | `http://pi-harness:8090` | 容器内网常驻服务；`/internal/*` 由 Nginx 外部阻断，仅经同源暴露 `/api/v1/runs/{id}/agent-stream` 与 `/steer` |
| **开发调试令牌** | `local-development-token-change-me` | 仅限本地 API 调试，生产环境禁用 |

### 无密钥离线演示

若需在不配置外部模型密钥的环境中体验完整流程，可在 `.env` 中显式设置 `VERSO_PROVIDER=mock`，使用合成结果跑通文本创作、审核与编排链路（不代表真实模型质量或外部服务验收）。

---

## 账号模型服务配置

登录后可在顶栏打开 **「模型服务配置」**，按账号独立管理四类模态连接与 Fernet 加密凭证：

| 模态 | 已注册预设与协议支持 |
| :--- | :--- |
| **文字** | `pi-ai` 原生流式适配：OpenAI Chat Completions、OpenAI Responses、Anthropic Messages、Google Gemini、DashScope 原生文字/多模态，支持自定义中转站与已保存本地/内网端点 |
| **图片** | OpenAI Images、智谱 CogView、火山 Seedream、SiliconFlow、Google Gemini、DashScope 千问图像 |
| **视频** | 火山 Seedance、智谱 CogVideo、阿里 Wan、可灵 Kling、Vidu、MiniMax 海螺、Google Gemini Omni、xAI Grok Imagine、自定义 Veo |
| **语音** | DashScope Qwen TTS、SiliconFlow（CosyVoice2 / MOSS-TTSD）、OpenAI TTS |

- **显式能力验证**：已登记的精确文字模型直接使用已知能力；未知文字模型可在保存后点击「同意并验证模型」，由系统发送合成测试校验结构化输出、工具调用与图片输入能力（供应商可能计费）。
- **凭证冻结与任务重试**：新任务启动时冻结当前账号连接快照，后续修改配置仅影响新任务；失败任务支持保留原配置「重试任务」或复用原输入「使用当前配置重新发起」（`POST /api/v1/runs/{id}/restart`）。

<details>
<summary><strong>自定义语音音色目录接口协议</strong></summary>

自定义网关可在同一 Base URL 下提供 `GET /audio/voice-catalog?model=<模型 ID>`（Bearer 鉴权），返回如下 JSON 结构：

```json
{
  "models": {
    "<模型 ID>": [
      {
        "id": "voice-id",
        "label": "音色名称",
        "description": "音色描述（可选）"
      }
    ]
  }
}
```

</details>

---

## 项目结构

<details open>
<summary><strong>展开 / 收起仓库目录一览</strong></summary>

```text
Verso/
├── pi-harness/                  # TypeScript Pi Multi-Agent Harness（独立常驻 Node 24 服务）
│   ├── src/packages/            # 5 个专业智能体 Package（制片/编剧/导演/美术/审查）与 11 份单一来源 Skills
│   ├── src/extensions/          # 4 个核心 Pi Extensions（context-budget / authority-guard / deterministic-repair / orchestration-hitl）
│   ├── src/providers/           # pi-ai 流式适配器、显式能力模型解析与 URL/SSRF 策略
│   ├── src/mcp/                 # Streamable HTTP MCP 客户端与终结型交付工具
│   ├── src/runtime/             # 多智能体 Runner、租约心跳与会话快照存取
│   ├── src/server/              # HMAC 鉴权、Redis/SSE 活动流广播与 Steering 接口
│   └── Dockerfile               # 独立 Node 24 生产镜像
├── backend/                     # FastAPI 无头领域控制面、MCP Server、媒体工厂与后台 Worker（纯 Python 镜像）
│   ├── app/
│   │   ├── api/                 # REST API 路由、Redis 唤醒 SSE 与 /internal/harness/* 内部控制面
│   │   ├── application/         # 业务编排、签名控制面、确定性工作流状态机与结构化自纠校验
│   │   ├── domain/              # 领域模型、能力声明与协议合同
│   │   ├── agents/              # 领域内容契约与结构校验（剧本 / 分镜 / 表演 / 提炼 / 大纲）
│   │   ├── providers/           # 媒体适配层（图片 / 视频 / 语音）、连接探活与 pi-harness 文本代理
│   │   ├── media/               # 受限媒体子进程、解码校验与 FFmpeg 渲染
│   │   ├── storage/             # 私有 MinIO / S3 与本机对象存储、安全回收
│   │   ├── persistence/         # SQLAlchemy 模型、不可变触发器与事务后事件唤醒
│   │   ├── workers/             # Celery 应用、6 类独立队列 Worker 与密钥运维
│   │   └── mcp/                 # 内网 Streamable HTTP MCP Server (/internal/mcp)
│   ├── migrations/              # Alembic 数据库迁移脚本
│   ├── tests/                   # 后端单元测试与集成测试
│   └── pyproject.toml
├── fronted/                     # Next.js 16 + TypeScript 前端（目录名为 fronted）
│   ├── src/app/                 # App Router 页面、布局与同源 API 代理
│   ├── src/features/            # 按业务域拆分的模块（画布 / 编辑 / 资产 / 音视频 / 渲染等）
│   ├── src/components/          # shadcn/ui 基础组件与共享展示组件
│   ├── src/lib/                 # 浏览器客户端、服务端代理与路由工具
│   ├── tests/                   # Playwright 端到端回归测试
│   └── README.md                # 前端详细架构与路由说明
├── assets/                      # 品牌视觉、图标与架构图 SVG 资源
├── infra/                       # 基础设施镜像（私有 MinIO 构建等）
├── .github/workflows/           # CI 流水线（后端测试、静态检查、前端构建与 E2E）
├── compose.yaml                 # 全栈服务与多队列 Worker 编排
├── .env.example                 # 环境变量配置模板
├── PRODUCT.md                   # 产品定位与品牌原则
├── DESIGN.md                    # 视觉与交互设计规范
└── LICENSE                      # MIT 许可证
```

</details>

---

## 本地开发与验证

### 后端与 Pi Harness

在仓库根目录准备依赖。为 API、Worker 与 Harness 注入相同的独立 `VERSO_INTERNAL_HARNESS_SECRET`，生产环境至少 32 个字符。仅允许内网访问 Harness 和 `/internal/`。本地环境变量示例见 [.env.example](.env.example)。

```powershell
npm --prefix pi-harness ci
npm --prefix pi-harness run typecheck
npm --prefix pi-harness run build
npm --prefix pi-harness test

# 在独立终端中运行 Harness
$env:VERSO_API_URL = "http://127.0.0.1:8000"
npm --prefix pi-harness start -- --port 8090

# 在另一个终端进入 backend，配置测试或开发数据库
Set-Location backend
$env:VERSO_PI_HARNESS_URL = "http://127.0.0.1:8090"
uv sync
uv run alembic upgrade head
uv run ruff check .
uv run mypy
uv run pytest -q tests/test_event_streams.py tests/test_internal_harness_control.py
uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

> [!NOTE]
> 本地调试媒体与异步任务时，需要启动 6 个独立队列进程（`workflow`、`generation.interactive`、`generation.batch`、`scheduler.control`、`generation.recovery`、`generation.import`）及 `beat`。媒体导入用单并发，Windows 环境需附加 `--pool=solo`。具体命令可参考 [compose.yaml](compose.yaml)。

### 前端工作台（在 `fronted/` 目录执行）

```powershell
npm ci
$env:VERSO_PI_HARNESS_PROXY = "http://127.0.0.1:8090"
npm run dev          # 开发服务器：http://127.0.0.1:3000

# 类型检查、格式校验、生产构建与 E2E 测试
npm run typecheck
npm run format:check
npm run build
npm run test:e2e     # 自动启动临时 SQLite、API、已构建的 Harness 和离线模型，不触碰业务库或收费模型
```

更多前端目录职责、渲染边界、URL 路由与部署细节请查阅 [fronted/README.md](fronted/README.md)。

---

## 安全、存储与运维参考

<details>
<summary><strong>凭证加密、密钥轮换与出站网络安全</strong></summary>

- **凭证加密**：API 与所有 Worker 共用同一把 Fernet 主密钥。开发环境首次使用时自动生成至 `backend/.local/service-secrets/master.key`（Compose 挂载于 `service-secrets` 卷）；正式部署应通过 `VERSO_SERVICE_ENCRYPTION_KEY` 或 `VERSO_SERVICE_ENCRYPTION_KEY_FILE` 二选一注入稳定密钥，并与数据库同步备份。
- **密钥轮换**：将新密钥设为主密钥，旧密钥通过 `VERSO_SERVICE_ENCRYPTION_PREVIOUS_KEYS`（JSON 数组）或 `_FILE` 注入，在 `backend/` 依次执行：
  ```powershell
  uv run python -m app.workers.service_keys check
  uv run python -m app.workers.service_keys rotate --apply --actor <运维身份>
  ```
  完成后重启全部进程，移除旧密钥并再次 `check` 通过后撤下旧密钥。
- **出站安全**：Python 后端与 `pi-harness` 执行等价的静态 URL 校验与代理策略——支持 HTTP/HTTPS、自定义端口、已保存的本地/内网中转站与环境代理（`HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY`），同时严格阻断云元数据地址（如 `169.254.169.254`、`metadata.google.internal`）、混淆数字 IP、未保存私网地址、URL 凭据、查询参数与 HTTP 重定向。生产部署仍须配合网络层出站防火墙控制 DNS 解析后的目的地址。
- **配置隔离与审计**：读取接口不返回明文或密文，浏览器不持久化 API Key；个人配置审计可通过 `GET /api/v1/me/model-services/audit` 分页查询。

</details>

<details>
<summary><strong>媒体子进程隔离与上传校验规格</strong></summary>

- **统一校验上限**：
  - 静态 PNG/JPEG：最大 `1 MiB`、`400 万像素`、最长边 `4096`
  - UTF-8 TXT/Markdown：最大 `256 KiB`
  - WAV/MP3/Ogg 音频：最大 `32 MiB`、`600 秒`、`48 kHz`、双声道
  - 静态 TTF/OTF 字体：最大 `8 MiB`、`2 万字形`
- **子进程资源与并发限制**：上传探测、文本编码解析与 FFmpeg 渲染共用固定操作的媒体子进程入口，不含服务凭证；单父进程最多并发 2 项（等待准入最多 3 秒），单次限内存 `512 MiB`、CPU `12 秒`、墙钟 `20 秒`。
- **操作系统隔离**：Linux 部署要求内核支持 **Landlock ABI >= 3** 并安装 `libseccomp2`（后端镜像已内置），子进程禁止新文件写入、网络 Socket 与额外 exec，不自动降级；Windows 仅作开发路径，使用 Job Object 实施 CPU/内存/单进程限制。

</details>

<details>
<summary><strong>对象存储、来源权利与安全回收</strong></summary>

- **存储后端**：支持私有 MinIO/S3（Compose 默认，自动启用桶版本化）与本机私有目录（`VERSO_ASSET_STORAGE_PATH`）。S3 临时上传签名最长 300 秒，经完成接口完整解码校验并复制至不可覆盖对象后才登记回执。
- **来源与使用权清单**：通过 `GET /api/v1/projects/{project_id}/rights` 查询故事、参考图、音频、音乐与字体的来源与授权声明。
- **安全清理流程**：项目 `Owner` 可通过 `POST /api/v1/projects/{project_id}/storage-cleanups` 扫描指定命名空间生成清理计划，观察 1 小时后逐项执行（24 小时后需重新扫描）。临时上传在签名过期且满 24 小时宽限后可清理；孤立对象保留至少 7 天；终态任务中间物保留至少 24 小时；删除前强制复验全部文件/历史资产引用与 S3 精确 `VersionId`。

</details>

<details>
<summary><strong>媒体调度、队列治理与上下文上限</strong></summary>

- **并发与公平调度**：通过 `VERSO_MEDIA_EXECUTION_POLICY` 配置供应商/项目并发、暂停指定供应商、超时与指数退避。支持 `INTERACTIVE` 与 `BATCH` 队列（默认 3:1 权重轮转，并发 > 1 时默认保留 1 个交互槽位）。
- **租约与对账**：通过 `VERSO_MEDIA_LEASE_SECONDS`、`VERSO_MEDIA_HEARTBEAT_SECONDS`（须小于租约一半）与 `VERSO_MEDIA_POLL_SECONDS` 控制执行租约与异步轮询；死信可通过 `POST .../generation-jobs/{job_id}/replay` 显式重放。
- **队列排查**：
  - 业务积压：`GET /api/v1/projects/{project_id}/generation-jobs/queue`
  - Redis 队列长度：`docker compose exec redis redis-cli LLEN generation.interactive`
  - Worker 路由核对：`docker compose exec worker-scheduler /app/.venv/bin/celery -A app.workers.celery_app:celery_app inspect active_queues`
- **有限任务上下文**：通过 `VERSO_CONTEXT_LIMITS` 配置（默认 `262144` bytes / `64` 资产 / `100` 故事设定 / 前后 `1` 邻镜 / `5` 历史；硬上限 `524288` bytes / `64` / `100` / `2` / `10`），必需视觉规范与锁定字段绝不静默截断。

</details>

---

## 当前边界

> [!IMPORTANT]
> 本项目适用于本地演示、团队内部创作流验证与持续开发。若计划对外公网部署，请务必：
> 1. 替换所有默认密钥（`VERSO_JWT_SECRET`、`VERSO_FILE_GATEWAY_SECRET`、`VERSO_INTERNAL_HARNESS_SECRET`、`VERSO_SERVICE_ENCRYPTION_KEY`、MinIO/PostgreSQL 凭据）并禁用开发令牌；
> 2. 配置 HTTPS TLS 终止、可信代理（`VERSO_TRUSTED_PROXY_IPS`）、显式 `VERSO_AUTH_ALLOWED_ORIGINS` 与出站防火墙；
> 3. 使用独立 PostgreSQL 与启用版本化的私有 S3/MinIO，并定期同步备份数据库与凭证主密钥。

---

<div align="center">

<br />

<img src="assets/verso-mark.svg" width="32" height="32" alt="Verso" />

<br />

**verso.** — 面向 AI 漫剧与视觉叙事的多智能体创作平台

<p>
  <a href="PRODUCT.md">产品定位</a> &nbsp;·&nbsp;
  <a href="DESIGN.md">视觉设计规范</a> &nbsp;·&nbsp;
  <a href="fronted/README.md">前端说明</a> &nbsp;·&nbsp;
  <a href="LICENSE">MIT License</a> &nbsp;·&nbsp;
  <a href="#top">回到顶部 ↑</a>
</p>

</div>
