# Verso MCP

[Pi Harness](../../../pi-harness/README.md) 通过内网 Streamable HTTP 访问 Python 的 `/internal/mcp`。Compose 中地址为 `http://api:8000/internal/mcp`，外部 Nginx 对 `/internal/` 返回 404。生产部署使用独立的 `VERSO_INTERNAL_HARNESS_SECRET`，禁止记录密钥、签名头和原始请求体。

每个请求都按 Harness 的签名合同携带 `X-Verso-Timestamp`、`X-Verso-Run-Scope`、`X-Verso-Lease` 和 `X-Verso-Signature`。后端验证签名、当前运行权限和租约，并检查请求携带的 Origin。JSON-RPC 使用 POST，可协商 JSON 或单条 SSE 响应。通知返回 202，DELETE 返回 204，独立 GET 流返回 405。

`tools/list` 按角色、当前阶段、运行授权、冻结工具清单与数据前置条件动态过滤。例如，缺少冻结叙事上下文时不会提供 `verso_query_story_facts`。`tools/call` 重新计算可用清单，按 inputSchema 校验参数并检查额度和 `_meta.idempotency_key`。同一调用使用相同的幂等键，外部工作未完成时可返回 `PENDING_EXTERNAL`。

以下为项目只读工具。其他领域工具按当前授权与阶段提供。

| 工具 | 允许的角色 | 查询范围 |
| --- | --- | --- |
| `verso_read_content` | 编剧、导演、美术指导、连续性审查 | 本剧集已批准的剧本，可选择场次 |
| `verso_query_story_facts` | 编剧、导演、连续性审查 | 本次运行的冻结叙事上下文，可筛选场次、故事时间和角色 |
| `verso_read_shot_context` | 导演、美术指导、连续性审查 | 本剧集已批准的分镜和镜头 |
| `verso_read_visual_references` | 导演、美术指导、连续性审查 | 本项目的视觉规范和已批准参考 |
| `verso_read_production_status` | 制片 | 本次制片运行的计划、任务状态与预算 |
| `verso_read_review_evidence` | 制片、连续性审查 | 本次运行的证据与审查报告，制片也可查同一账号发起的直属委派审查 |
| `verso_preview_change_impact` | 制片、编剧、导演 | 本项目的资产版本变更影响。编剧限写稿和改稿阶段 |

七项工具均为只读。权限表给出各角色可被授予的工具。每次运行的实际清单还取决于工作流的授权、阶段和数据范围。
