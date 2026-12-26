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
