# Verso Pi Harness

本目录可单独安装、测试、构建和运行。需要 Node.js 22.19.0 或更高版本。生产镜像使用 Node.js 24.22.3，进程以 node 用户运行。

```sh
npm ci
npm run typecheck
npm run build
npm test
npm start -- --port 0
```

启动前通过运行环境注入非空 `VERSO_INTERNAL_HARNESS_SECRET`。配置 `VERSO_API_URL` 为 Python 内网服务源地址，默认 `http://backend:8000`。端口按命令行、`PORT`、8090 的顺序选择。启动输出仅含 ready 和实际端口。健康检查使用 `GET /health/live` 和 `GET /health/ready`。设置 `VERSO_REDIS_URL` 时就绪检查还要求订阅已建立。未配置 Redis 时事件只在本进程内广播。多实例部署将 steer 和 cancel 路由至执行实例，Redis 用于转发活动事件。

## 接入约定

Python 后端提供统一签名控制面。先将数据库迁移到 0081 或更高版本，配置 Python 的 `VERSO_PI_HARNESS_URL` 为该服务的内网源地址。双方使用同一份 `VERSO_INTERNAL_HARNESS_SECRET`，生产环境至少 32 字符，独立于 JWT、API Token 和文件网关密钥。内部接口只开放给受信任的服务网络。控制面承载运行快照与短期凭据，需保护传输和存储，禁用请求体、响应体和认证头日志。

签名实现见 `src/server/auth.ts`。双方使用同一密钥，按下列顺序以单个 LF 拼接 UTF-8 字段，无末尾换行，计算 HMAC-SHA256 小写十六进制值，放入 `X-Verso-Signature`。

1. `X-Verso-Timestamp` 的十进制 Unix 秒，允许正负 300 秒。
2. 大写 HTTP 方法。
3. 原始请求路径及查询串。
4. `X-Verso-Run-Scope` 的不透明作用域。
5. 领租后附加 `X-Verso-Lease` 的值，未领租时省略整行。
6. 原始正文的 SHA-256 小写十六进制值，GET 使用空字节串。

时间窗口内的重复请求由 Python 按运行、步骤、回合、请求摘要及幂等键去重。必须在每次操作时重验作用域、租约和当前权限。模型准入不能给未确认结果重新分配上游调用。

| 服务入口 | 输入和结果 |
| --- | --- |
| POST /internal/runs/execute | 签名的 `ExecuteRequest`，同步返回 `AgentLoopResult`。合同见 `src/runtime/harness.ts` 和 `src/tools/terminal-tools.ts`。 |
| POST /internal/runs/{runId}/cancel | 使用原运行作用域签名，中止在途调用和子运行。 |
| POST /internal/text/complete | 签名的 `{runId,loopId,stepKey,context,schema?}`。context 为 Pi Context，禁止工具。返回 `{text,usage}`。 |
| POST /internal/probe/turn | 使用专用作用域 `capability-probe` 签名，接收 `{connection,context,schema?}`。每次仅发送一个合成探测回合，仅允许 `probe_receipt` 工具，返回内容块、停止原因和用量。 |
| GET /api/v1/runs/{runId}/agent-stream | 先向 Python 验证权限，再发送 SSE。事件携带角色、运行标识、增量类型与字节数、工具状态或用量，省略原文。 |
| POST /api/v1/runs/{runId}/steer | 同样验证权限，正文 `{"text":"..."}`，202 表示已排入本机活动 Agent 的指导队列。 |

执行请求以 runId、loopId、stepKey、agent、stage、phase、seed 和 delivery 指明当前任务。seed 为文本或 Pi 用户消息内容块。角色只暴露本阶段交付工具与人工提问。schema 可传入 Python 发布的精确 JSON Schema，测试用 submit_result 必须提供 schema。必填的 `domainTools` 按名称升序列出至多 64 个不重复的候选工具，无授权和咨询子运行传 `[]`。delegates 声明可委派角色。两者都受 Python 实际授权约束。导演修订传入 revision 的 source、operation、scenes 和 remaining，分别对应完整工作稿摘要、操作键、原始场景和本轮可用补丁次数。每次 REVISE 仅提交一份回执。Python 合并后为新工作稿启动新的检查步骤，无补丁的干净回执才能用于 ACCEPT。

## Python 调用方

在短事务中调用 `app.application.harness_control.prepare_loop(db, seed, delivery, schema, delegates=...)`，保存交付合同并取得作用域。提交事务后再用 `HarnessClient(settings).execute(request, scope)`。请求的 stepKey 对应 seed.operation_key。取消用同一作用域调用 `cancel(run_id, scope)`。委派名单由 Python 冻结，咨询子运行独立领租，只交付建议，默认没有领域工具授权。人工决定由父运行发起。重复委派同一已完成的任务时，控制面返回已保存的结果。导演的 ESCALATE 属于已完成的修订决定，交给 Python 判断是否需要人工介入。

单次文字调用用 `delivery="text"` 建立循环，无结构化要求时使用空 schema。调用 `complete_text(request, scope)` 后，Pi 以 `text: true` 和请求摘要领租，按同一回合重放已结算消息。隔离测试先构建本目录，再使用 `local_harness_runtime(app, settings)`。测试启动器通过 `VERSO_HARNESS_HOST` 将 Node 和 Python 都绑定到回环地址。

事件和指导接口使用现有 Bearer 访问令牌。若由同源代理提供 Cookie，`verso_access` 必须是有效的访问令牌，写操作还要求受信任的 Origin 及与 `verso_csrf` 匹配的 `X-CSRF-Token`。对外源地址可通过 Python 的 `VERSO_AUTH_ALLOWED_ORIGINS` 配置。登录接口仍返回 Bearer 令牌，刷新 Cookie 不授予运行权限。

## Python 端点

以下路径相对于 `/internal/harness/`，默认 POST。租约作用域内的 JSON 写请求附带 loopId、leaseId。空成功响应可返回 204。

| 路径 | 约定 |
| --- | --- |
| loops/{id}/claim | 绑定 runId、stepKey、agent、父子关系和冻结请求摘要，返回 leaseId 和 leaseSeconds。 |
| loops/{id}/heartbeat | 每三分之一租期调用，只有 `{valid:true}` 续期。 |
| loops/{id}/state | GET 返回 `{state?,actions?}`，actions 按时间排序并包含 progress。PUT 原子保存 `{state}`。 |
| loops/{id}/tool-catalog | 只接收 loopId、leaseId，返回 `{tools,catalogSha256}`。首次冻结完整声明，恢复先复核授权，再核对目录摘要。超时 10 秒。 |
| loops/{id}/invoke-tool | 另传 name、callId、idempotency_key、arguments，返回 `{content,details,isError}`。按当前轮已结算模型回执核对身份和原始参数。超时 30 秒。 |
| loops/{id}/actions | 幂等写入工具名、调用 ID、参数摘要、状态或导演修订进展。 |
| loops/{id}/questions | 持久化问题及 WAITING_HUMAN。 |
| loops/{id}/submit | 接收 name、args、idempotency_key。返回 `{accepted:true,result}` 或 `{accepted:false,recoverable:true,errors:[{path,code}]}`。可恢复校验也接受 HTTP 422。 |
| loops/{id}/delegate | 返回 `{request,scope}`，为子运行分配独立身份、输入和受限权限。 |
| loops/{id}/finish | 保存状态、结果或停止码。等待人工或外部回执的任务以原冻结请求附加 resume 恢复。 |
| gateway/admit | 按 runId、loopId、stepKey、turn 和 requestSha256 准入。返回 `{callId,connection}` 或 `{replayedMessage}`。字段见 `src/providers/model-resolver.ts`。 |
| gateway/settle | 按 callId 幂等保存 usage 和 message 或 errorCode。UNKNOWN_OUTCOME 需要对账。 |
| auth/verify-run | 校验 runId、action、用户认证和来源信息。只有 `{allowed:true}` 放行。 |

两项工具操作均使用无查询参数的 POST、UTF-8 JSON、有效运行签名和活跃租约。每轮 `ToolRegistry` 合并本地工具与候选名称和授权目录的交集，项目查询再按角色的 reads 裁剪。执行时保留原始参数，发送模型前恢复真实 Schema，预算也以该投影计算。仅显式标记 `deduplicateReads` 的查询按参数与资源版本去重。只有提供 manifest_id、source_id、sha256、summary 与 optional 的只读结果可以折叠。

`callId` 保留模型给出的 1 至 512 个可见 ASCII 字符。幂等键为 `loop-` 加紧凑 JSON 数组 `[stepKey,callId]` 的 SHA-256 十六进制值。等待外部任务时保留原轮次，恢复时复用已完成的工具回执。致命控制面错误立即中止循环。调用发出后断连或响应损坏使用 `TOOL_OUTCOME_UNKNOWN`，恢复沿用原调用身份，模型计费对账单独处理。

发布时先暂停新循环和委派，确认在途任务、人工与外部等待、子运行、活跃租约和待对账调用均已排空，再同步切换 API、Worker 与 Harness。保留历史绑定和冻结证据原样可查。

模型端点执行静态 URL 检查。私有端点须有 savedEndpoint 授权。默认禁止查询参数，协议层仅允许 SDK 生成的固定流式查询。按部署网络配置 HTTP_PROXY、HTTPS_PROXY、ALL_PROXY、NO_PROXY。部署侧还应通过出站网络策略控制 DNS 解析后的目的地址。

详细验证范围见 [验收记录](VERIFICATION.md)。
