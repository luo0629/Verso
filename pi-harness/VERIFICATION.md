# Pi Harness 独立服务验收记录

2026-12-26 · 未编号实施 · 仓库基线 `68f161a6b2342c8a621fcbd0628b08b109c999a9`

本次范围为架构改造方案中的顶层 TypeScript 服务。全部新增文件位于 `pi-harness/`。已有 Python 领域校验、工具合同、网络策略和创作规范作为实现依据。Python 控制面尚待接入，[接入约定](README.md) 记录了本次确定的签名串、请求体、租约、恢复、授权和回执格式。未操作业务数据库，模型端使用本地合成 SSE 数据，未发送用户素材或发起真实计费调用。

## 本地验证

| 环境或路径 | 实际结果 |
| --- | --- |
| Windows PowerShell，Node 24.9.0，npm 11.10.0 | npm install 生成 package-lock.json。npm ls --depth=0 确认三个 Pi 包均为 1.6.1，MCP SDK 为 1.32.3。npm run typecheck、npm run build、npm test 均退出 0。另用 tsc 对测试源码执行 strict、ES2023、NodeNext 检查通过。 |
| Linux，Node 24.22.3 bookworm-slim | Docker 构建层执行 npm ci。隔离测试层依次执行 npm run typecheck、npm run build、npm test 通过。两个平台均为 6 个测试文件、119 项通过，0 项跳过。 |
| Docker 生产镜像 | docker build -t verso-pi-harness:local . 成功。生产阶段移除开发依赖。容器内 UID 1000，加载编译后的五个角色包，启动 dist/index.js --port 0，解析 JSON 端口，live 和 ready 均 200，SIGTERM 退出码 0。 |
| 技能 | 11 份源文件与编译副本逐项比对一致。另核对 6 份原始技能的完整规范均被保留。 |
| TLS | 用一次性本地证书和 HTTPS 回环服务验证 localhost 的 SNI、Host 和信任链。改用不匹配的 IP 得到 ERR_TLS_CERT_ALTNAME_INVALID。临时证书及密钥已清理。 |
| Redis | 隔离 Redis 7.4 容器内验证两个独立 EventBroker 的订阅、跨实例转发和发布端去重。两侧各收到同一事件一次，测试容器已停止。 |

npm 安装输出含传递依赖 node-domexception 的弃用提示，镜像内 npm 还提示 protobufjs 的安装脚本授权。构建和生产启动均成功。

## 测试覆盖

- network-policy.test.ts 共 84 项。覆盖原始地址、混淆 IPv4、IDNA、IPv6、私网授权、云元数据、端口、代理与绕过规则、真实 HTTP 代理、压缩、重定向和限定查询串。
- pi-ai-adapter.test.ts 共 8 项，provider-wire.test.ts 共 4 项。覆盖五种显式协议、工具及图像能力限制、流式传输、精确缓存读写与费用字段、结构化文本、已结算重放和未知结果。
- skills-and-packages.test.ts 共 5 项。覆盖候选清单冻结、换行规范化、字节数与前置元数据、目录限制和哈希不匹配。
- extensions.test.ts 共 10 项。覆盖重复记忆与证据、可选内容折叠、必要字段保护、租约、版本变化、字段联动、截断保护、两步验收、无进展恢复、委派、人工与外部等待和插话。
- harness-server.test.ts 共 8 项。通过回环 HTTP、Streamable HTTP MCP 和真实 Pi Agent 验证签名、租约绑定、SSE、插话、可恢复提交、取消、子会话、两类恢复和单次文本。故障测试在模拟控制面保存结算后断开响应，关闭旧服务并创建新服务重放，断言上游请求和交付各一次。

首次类型检查暴露 SDK 事件流类型导出和空响应泛型问题，已改用工厂并修正响应处理。单独检查测试源码时发现联合类型和 ES2024 Promise API 问题，已修复并复验。未删除用例或放宽失败断言。

## current-implementation-cleanup 审查

1. **执行路径**。HTTP 执行入口和单次文本入口共用准入、Pi 流式调用和结算路径。未引入实现版本、灰度配置、旧进程桥接或失败切换。已结算重放只复用控制面回执。源码和构建脚本无其他工作区包的运行时依赖。
2. **接口和记录**。控制面统一使用签名 HTTP，MCP 通过调用元数据携带幂等键。恢复核对冻结请求摘要和技能哈希。预算操作只投影模型上下文，保留原会话、精确来源和业务版本。本次没有迁移、改写或删除历史数据。原有后端和前端按范围保持原状。
3. **能力声明**。仅凭显式 protocol 选择协议适配器。发往 Pi 的内部路由使用固定标识以隔离 SDK 自动识别，发送时绑定授权端点及真实模型。工具、图片数量和字节数由 capabilities 决定。协议参数和两种固定查询串集中在 providers 内。未依据供应商、域名或模型名称推断能力。

## 验收边界

上述结果仅证明独立服务在本地和 Linux 容器的行为。Python 权限、事务、计费与对账依赖后续控制面实现。当前验证未包含真实 Python 服务、生产模型、双数据库、前端浏览器或最终精确 SHA 完整 CI。运行时、依赖和公共合同改动仍需在集成提交上按仓库要求运行完整 CI。未提交、推送或修改业务任务关闭状态。

## 2026-12-31 统一工具注册与内部签名调用

本次未编号实施基于 `34e2d46ac4b108d30621abcce775b88e2c117b6d` 的本地工作树。测试使用隔离 SQLite、回环 HTTP 和合成模型数据。没有提交、推送、访问业务数据库或发起计费调用。

| 验收项 | 本地证据 |
| --- | --- |
| AC-1 旧入口与依赖 | 旧内网路径 GET、POST、DELETE 均为 404，原公开路径仍为 404。npm 移除直接 SDK 依赖，锁文件仅保留第三方可选 peer 元数据。清空 dist 后重建，源码和产物均无旧工具目录。 |
| AC-2 注册与参数 | 注册测试覆盖本地及后端来源、保留名和重名拒绝、候选工具与角色查询交集。执行使用开放对象，真实 Schema 投影同时用于模型、上下文预算与请求摘要。协议测试验证 512 字符组合调用 ID。 |
| AC-3 安全与中止 | 签名测试覆盖原始字节、过期及重复头、Origin、路径与租约、重复键、非有限数和参数类型。实际 Pi 循环在调用冲突或断连后不再准入模型、不交付、不写普通事件。工具超时与模型结算未知使用独立错误码。 |
| AC-4 目录与去重 | 签名目录复查授权、工作流、阶段及前置条件。验证名称排序、空授权、授予新工具不扩权、撤权优先、对象键重排、描述及 Schema 漂移和缺失冻结目录。七项查询仅精确内容与镜头上下文去重，导演检查按领域操作执行。 |
| AC-5 回执与恢复 | 真实导演修复保留 6 次模型请求、3 次检查和 PROGRESS。覆盖成功及失败回放、同键并发、已提交工具与事件的崩溃窗口、非证据批次末尾完成、连续外部等待、人工恢复的绑定、相同图片不同授权文件、撤权和观察记录复用。 |
| AC-6 清理审查 | 见下列三项结论。 |

### current-implementation-cleanup 三项结论

1. 入口与执行路径统一。每轮独立装配本地与后端工具，控制面仅接受固定签名调用。无新旧协议分流、开关、回退路径或外部客户端占位。
2. 当前接口只接受显式且有序的 `domainTools`，拒绝旧字段及双字段。调用 ID 仅用于核对模型历史，不改写持久化的领域请求及反馈。本次没有数据库迁移、旧摘要兼容或历史快照重写。
3. 角色、授权、工具类型和去重能力均由显式声明决定。模型使用原有协议适配层与能力合同，未引入按供应商、模型名、域名或工具名前缀推断能力的逻辑。

### 本地检查与发布边界

- `pi-harness`：`npm run typecheck`、`npm run build`、`npm test` 均退出 0；Vitest 9 个测试文件共 145 项通过；清空并重建后 `pi-harness/dist` 无旧 `mcp/` 产物残留。
- Python 静态检查：`uv run ruff check .` 通过、`uv run ruff format --check .`（979 个文件）通过、`uv run mypy app`（503 个源码文件）无错误；`docker compose config --quiet` 通过。
- Python 关联回归（隔离 SQLite，未引入任何额外 Python 依赖）：9 组受影响测试（`test_harness_tools.py`、`test_harness_project_reads.py`、`test_internal_harness_control.py`、`test_director_structured_repair.py`、`test_director_revision.py`、`test_agent_loop_recovery.py`、`test_agent_external_wait.py`、`test_agent_runtime.py`、`test_llm_service.py`）通过 155 项、跳过 2 项 PostgreSQL 专项；回滚无关 `httpx2` 改动后核心 6 组并行复跑通过 67 项、跳过 1 项 PostgreSQL 专项。
- 此处不关闭业务任务。按 [AGENTS.md](../AGENTS.md) 要求，最终提交上的完整 CI（`Arclight-CI: full` 并配合 `workflow_dispatch(full=true)` 核验实际 `mode=full` 与 `head_sha`）、PostgreSQL 专项、镜像构建和生产浏览器验证仍待提交推送后完成。发布前还需确认旧循环与等待已排空，并完成 API、Worker、Harness 同步切换冒烟。
