<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/verso-hero-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="assets/verso-hero-light.svg" />
  <img src="assets/verso-hero-light.svg" alt="Verso — 面向 AI 漫剧与视觉叙事的多智能体创作平台" width="100%" />
</picture>

<br /><br />

<h3>面向 AI 漫剧与视觉叙事的多智能体创作平台</h3>
<p><sub>将故事灵感、剧本、分镜、视觉资产、镜头媒体与成片导出收拢为一条可审核、可追踪、可恢复的生产流水线。</sub></p>

<p>
  <a href="pi-harness/package.json"><img src="https://img.shields.io/badge/%CF%80_Pi_Harness-1.6.1-292b24?style=flat&labelColor=d6f64c&color=292b24" alt="Pi Harness 1.6.1" /></a>
  <a href="backend/pyproject.toml"><img src="https://img.shields.io/badge/Python_3.12+-FastAPI-292b24?style=flat&logo=fastapi&logoColor=d6f64c&labelColor=292b24&color=3f4437" alt="Python FastAPI" /></a>
  <a href="fronted/package.json"><img src="https://img.shields.io/badge/Next.js-16-292b24?style=flat&logo=nextdotjs&logoColor=fdfdf9&labelColor=292b24&color=3f4437" alt="Next.js 16" /></a>
  <a href="compose.yaml"><img src="https://img.shields.io/badge/PostgreSQL_17-Redis_7.4-292b24?style=flat&logo=postgresql&logoColor=d6f64c&labelColor=292b24&color=3f4437" alt="PostgreSQL & Redis" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-292b24?style=flat&labelColor=292b24&color=686b60" alt="MIT License" /></a>
</p>

<p>
  <a href="#核心特性">核心特性</a> &nbsp;·&nbsp;
  <a href="#创作流水线">创作流水线</a> &nbsp;·&nbsp;
  <a href="#系统架构">系统架构</a> &nbsp;·&nbsp;
  <a href="#快速开始">快速开始</a> &nbsp;·&nbsp;
  <a href="#本地开发">本地开发</a>
</p>

</div>

---

**Verso** 面向个人创作者与漫剧制作团队，采用 **内容优先、人机共审、版本不可变** 的工程范式：模型专注专业创作与结构化自纠，代码与数据库严格守护版本一致性、审核门禁、并发调度与成片交付。

## 核心特性

<table>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/icons/canvas.svg" width="32" height="32" alt="贴纸画布" /><br />
      <strong>贴纸画布与多角色协作</strong>
      <p>基于 Next.js 16 与 React Flow 构建的视觉叙事工作台，支持自由拼贴拖拽、真实版本连线、列表视图切换，以及 Owner / Editor / Viewer 权限协作。</p>
    </td>
    <td width="50%" valign="top">
      <img src="assets/icons/agents.svg" width="32" height="32" alt="Pi 多智能体" /><br />
      <strong>Pi 多智能体与实时 Steering</strong>
      <p>独立常驻的 <code>pi-harness</code> 承载制片、编剧、导演、美术指导、连续性审查 5 个角色包、11 份 Skills 与 4 个生命周期 Extensions，支持实时剧组流观测与运行中插话纠偏。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/icons/visual-bible.svg" width="32" height="32" alt="视觉资产库" /><br />
      <strong>视觉资产库与 Visual Bible</strong>
      <p>统一管理角色、场景、道具与风格四类目录，内置乐观锁、不可变原图候选审核、引用反查与逐字段版本化的视觉规范。</p>
    </td>
    <td width="50%" valign="top">
      <img src="assets/icons/multimodal.svg" width="32" height="32" alt="多模态成片" /><br />
      <strong>多模态生产与 FFmpeg 成片交付</strong>
      <p>按账号独立配置文字、图片、视频、语音四类模型服务，打通镜头生成、配音合成、字幕与时间轴编排及真实 MP4 渲染导出。</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <img src="assets/icons/lineage.svg" width="32" height="32" alt="精确依赖追踪" /><br />
      <strong>精确依赖与不可变版本</strong>
      <p>数据库触发器保护历史内容与冻结上下文，通过 <code>DependencyManifest</code> 实现上游变更影响分析与确定性失效传播。</p>
    </td>
    <td width="50%" valign="top">
      <img src="assets/icons/reliability.svg" width="32" height="32" alt="高可靠调度" /><br />
      <strong>强治理控制面与隔离调度</strong>
      <p>HMAC 签名控制面、租约心跳与 6 独立 Celery 队列协同调度，配合网关限额熔断与 Linux Landlock + seccomp 媒体隔离。</p>
    </td>
  </tr>
</table>

---

## 创作流水线

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/pipeline-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="assets/pipeline-light.svg" />
  <img src="assets/pipeline-light.svg" alt="Verso 端到端创作流水线" width="100%" />
</picture>

> [!NOTE]
> 剧本、分镜与视觉资产候选均设有版本绑定的人工审核门禁，未通过审核的中间结果不会流向下一环节，确保每次迭代可回溯、不漂移。

---

## 系统架构

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg" />
  <img src="assets/architecture-light.svg" alt="Verso 系统架构图" width="100%" />
</picture>

<br />

| 服务模块 | 技术栈 | 核心职责 | 文档入口 |
| :--- | :--- | :--- | :--- |
| **`pi-harness/`** | Node 24 · TypeScript · `pi-agent-core` · `pi-ai` | 多智能体运行时、11 份 Skills、4 个 Extensions、本轮 `ToolRegistry`、SSE 实时剧组流与中途 Steering | [pi-harness/README.md](pi-harness/README.md) |
| **`backend/`** | Python 3.12+ · FastAPI · SQLAlchemy 2 · Celery 5.5 | 无头领域服务、不可变版本库、审批状态机、统一签名控制面 `/internal/harness/*`（含 `tool-catalog` / `invoke-tool`）与 6 队列媒体工厂 | [compose.yaml](compose.yaml) |
| **`fronted/`** | Next.js 16 · React 19 · Tailwind v4 · React Flow | 贴纸画布、资产与审核工作台、实时活动流订阅与运行中插话控制 | [fronted/README.md](fronted/README.md) |
| **基础设施** | PostgreSQL 17 · Redis 7.4 · MinIO / S3 · FFmpeg | 不可变持久化存储、实时事件唤醒、版本化对象存储与成片渲染 | [.env.example](.env.example) |

<details>
<summary><strong>查看仓库目录结构</strong></summary>

```text
Verso/
├── pi-harness/              # 常驻 TypeScript 多智能体运行时
│   └── src/
│       ├── packages/        # 5 个专业角色包与 11 份单一来源 Skills
│       ├── extensions/      # context-budget / authority-guard / deterministic-repair / orchestration-hitl
│       ├── tools/           # ToolRegistry、内部签名领域调用与终结型交付工具
│       ├── providers/       # pi-ai 流式适配、显式能力模型解析与 SSRF 策略
│       ├── runtime/         # 多智能体 Runner、租约心跳与会话快照存取
│       └── server/          # HMAC 鉴权、SSE 广播与 Steering 接口
├── backend/                 # Python 无头领域控制面与异步媒体工厂
│   ├── app/
│   │   ├── api/             # 公开 REST API、SSE 与 /internal/harness/* 控制面
│   │   ├── application/     # 领域编排、工具授权执行、工作流状态机与结构化修复
│   │   ├── domain/          # 领域模型、能力声明与协议合同
│   │   ├── agents/          # 剧本 / 分镜 / 表演 / 提炼 / 大纲结构契约
│   │   ├── providers/       # 多模态媒体适配层与连接探活
│   │   ├── media/           # 受限媒体子进程、解码校验与 FFmpeg 渲染
│   │   ├── storage/         # 私有 MinIO / S3 与本机存储、安全回收
│   │   ├── persistence/     # SQLAlchemy 模型与不可变触发器
│   │   └── workers/         # Celery 6 队列 Worker 与密钥运维
│   ├── migrations/          # Alembic 迁移脚本
│   └── tests/               # 单元测试与集成测试
├── fronted/                 # Next.js 16 前端工作台（目录名为 fronted）
├── assets/                  # 品牌视觉、图标与架构图 SVG
├── infra/                   # 基础设施容器配置
├── compose.yaml             # 全栈编排
├── PRODUCT.md               # 产品定位与品牌原则
└── DESIGN.md                # 视觉与交互设计规范
```

</details>

---

## 快速开始

### 一键启动（推荐）

需要已安装 **Docker** 与 **Docker Compose**，在仓库根目录执行：

```bash
# macOS / Linux
cp .env.example .env && docker compose up --build -d
```

```powershell
# Windows PowerShell
Copy-Item .env.example .env; docker compose up --build -d
```

首次启动会自动完成数据库迁移与私有 MinIO 桶初始化。启动后即可访问：

| 入口 | 地址 | 说明 |
| :--- | :--- | :--- |
| **Web 工作台** | [http://localhost:8080](http://localhost:8080) | 直接注册账号进入创作画布（Nginx 同源代理前端、API 与实时流） |
| **OpenAPI 文档** | [http://localhost:8000/docs](http://localhost:8000/docs) | FastAPI 交互式接口文档 |
| **离线演示模式** | `.env` 设置 `VERSO_PROVIDER=mock` | 无需外部模型密钥，使用合成结果体验完整编排与审核链路 |

### 模型服务配置

登录后在顶栏 **「模型服务配置」** 按账号独立管理四类模态连接（凭证经 Fernet 加密，任务启动时冻结快照，支持原配置重试或按新配置重新发起）：

| 模态 | 支持协议与主流预设 |
| :--- | :--- |
| **文字** | `pi-ai` 原生流式：OpenAI Chat / Responses、Anthropic Messages、Google Gemini、DashScope，支持自定义中转站与已保存私网端点 |
| **图片** | OpenAI Images、智谱 CogView、火山 Seedream、SiliconFlow、Google Gemini、DashScope 千问图像 |
| **视频** | 火山 Seedance、智谱 CogVideo、阿里 Wan、可灵 Kling、Vidu、MiniMax 海螺、Google Gemini Omni、xAI Grok Imagine、自定义 Veo |
| **语音** | DashScope Qwen TTS、SiliconFlow（CosyVoice2 / MOSS-TTSD）、OpenAI TTS |

> 未知文字模型保存后可在界面点击 **「同意并验证模型」** 进行显式能力探活（结构化输出、工具调用、图片输入），业务层绝不按模型名硬编码能力。

---

## 本地开发

环境要求：Node.js `24`、Python `>=3.12,<3.14`、[uv](https://docs.astral.sh/uv/)。API、Worker 与 Harness 需配置相同的 `VERSO_INTERNAL_HARNESS_SECRET`（环境变量模板见 [.env.example](.env.example)）。

**1. 启动 Pi Harness**

```bash
npm --prefix pi-harness ci
npm --prefix pi-harness run typecheck && npm --prefix pi-harness run build && npm --prefix pi-harness test

VERSO_API_URL=http://127.0.0.1:8000 npm --prefix pi-harness start -- --port 8090
```

**2. 启动 Python 后端**

```bash
cd backend
uv sync --dev
uv run alembic upgrade head
uv run ruff check . && uv run mypy app
uv run pytest -q tests/test_harness_tools.py tests/test_internal_harness_control.py

VERSO_PI_HARNESS_URL=http://127.0.0.1:8090 uv run uvicorn app.main:app --reload --port 8000
```

**3. 启动前端工作台**

```bash
cd fronted
npm ci
VERSO_PI_HARNESS_PROXY=http://127.0.0.1:8090 npm run dev   # http://127.0.0.1:3000

# 质量检查与离线 E2E（自动拉起隔离 SQLite / API / Harness）
npm run typecheck && npm run build && npm run test:e2e
```

> 本地调试异步媒体任务时，按 [compose.yaml](compose.yaml) 启动对应 Celery 队列 Worker 与 `beat`（Windows 需附加 `--pool=solo`）。

---

> [!IMPORTANT]
> 默认配置适用于本地开发与内网验证。公网部署前请替换所有默认密钥（`.env` 中的 JWT / 网关 / Harness / 加密主密钥与数据库凭据）、禁用开发令牌、启用 HTTPS TLS 与出站防火墙，并确保 Nginx 阻断外部对 `/internal/` 的访问。

---

<div align="center">

<br />

<img src="assets/verso-mark.svg" width="28" height="28" alt="Verso" />

<br />

**verso.** — 面向 AI 漫剧与视觉叙事的多智能体创作平台

<p>
  <a href="LICENSE">MIT License</a>
</p>

</div>
