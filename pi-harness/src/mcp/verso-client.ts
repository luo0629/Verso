import { Client } from '@modelcontextprotocol/sdk/client/index.js';
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js';
import type { AgentTool } from '@earendil-works/pi-agent-core';
import { actionKey, Failure, feedback, object } from '../common.js';
import type { SessionStore } from '../runtime/session-store.js';

export async function connectVerso(
  store: SessionStore,
  stepKey: string,
  allow: ReadonlySet<string>,
  signal: AbortSignal,
) {
  const client = new Client({ name: 'verso-pi-harness', version: '1.0.0' });
  const transport = new StreamableHTTPClientTransport(new URL('/internal/mcp', store.apiUrl), {
    fetch: store.signedFetch,
  });
  const tools: AgentTool<any>[] = [],
    readOnly = new Set<string>();
  const close = async () => {
    await client.close().catch(() => {});
  };
  signal.addEventListener('abort', () => void close(), { once: true });
  try {
    await client.connect(transport, { signal });
    let cursor: string | undefined;
    do {
      const list = await client.listTools({ cursor }, { signal });
      for (const tool of list.tools) {
        const { name, inputSchema } = tool;
        if (
          !allow.has(name) ||
          name.startsWith('submit_') ||
          ['request_human_decision', 'load_skill', 'delegate_agent', 'consult_art_director'].includes(name)
        )
          continue;
        if (tool.annotations?.readOnlyHint === true && name !== 'check_director_storyboard')
          readOnly.add(name);
        tools.push({
          name,
          label: name,
          description: tool.description ?? name,
          parameters: inputSchema,
          async execute(callId, args, abort) {
            const idempotency_key = actionKey(stepKey, callId);
            try {
              const result = await client.callTool(
                { name, arguments: args, _meta: { idempotency_key } },
                undefined,
                { signal: abort ? AbortSignal.any([signal, abort]) : signal },
              );
              const content = Array.isArray(result.content) ? result.content : [];
              const parts = content.flatMap((part) =>
                part.type === 'image' || part.type === 'text' ? [part] : [],
              );
              let details = result.structuredContent;
              if (!details && parts[0]?.type === 'text') {
                try {
                  details = object(JSON.parse(parts[0].text));
                } catch {
                  /* Plain text tool. */
                }
              }
              return {
                content: parts.length ? parts : feedback(details ?? {}).content,
                details,
                isError: result.isError === true,
              };
            } catch {
              throw new Failure('MCP_CALL_FAILED');
            }
          },
        });
      }
      cursor = list.nextCursor;
    } while (cursor);
    return { tools, readOnly, close };
  } catch {
    await close();
    throw new Failure('MCP_UNAVAILABLE', 502);
  }
}
