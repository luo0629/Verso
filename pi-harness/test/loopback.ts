import { createServer, type Server, type IncomingMessage, type ServerResponse } from 'node:http';
import { once } from 'node:events';
import { signHeaders, verifySignature } from '../src/server/auth.js';

export const secret = 'fixture-secret';
export const scope = 'fixture-scope';
export async function listen(server: Server) {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const addr = server.address();
  if (!addr || typeof addr === 'string') throw new Error();
  return 'http://127.0.0.1:' + addr.port;
}
export async function mock(
  handler: (req: IncomingMessage, res: ServerResponse, body: any) => void | Promise<void>,
  signed = false,
) {
  const errors: unknown[] = [];
  const server = createServer(async (req, res) => {
    try {
      const chunks = [];
      for await (const part of req) chunks.push(part);
      const raw = Buffer.concat(chunks);
      if (
        signed &&
        !verifySignature(
          secret,
          new Headers(req.headers as Record<string, string>),
          req.method!,
          req.url!,
          raw,
        )
      )
        throw new Error('signature');
      await handler(req, res, raw.length ? JSON.parse(raw.toString()) : {});
    } catch (error) {
      errors.push(error);
      res.writeHead(500);
      res.end();
    }
  });
  const url = await listen(server);
  return {
    url,
    errors,
    close() {
      server.closeAllConnections();
      server.close();
      if (errors.length) throw errors[0];
    },
  };
}
export function send(res: ServerResponse, value: unknown, status = 200) {
  res.writeHead(status, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify(value));
}
export function stream(
  res: ServerResponse,
  text: string,
  tool?: { id: string; name: string; args: unknown },
) {
  res.writeHead(200, { 'Content-Type': 'text/event-stream' });
  const chunk = (delta: unknown, finish_reason: string | null = null, usage?: unknown) =>
    res.write(
      'data: ' +
        JSON.stringify({
          id: 'chat-1',
          object: 'chat.completion.chunk',
          created: 1,
          model: 'chosen',
          choices: [{ index: 0, delta, finish_reason }],
          usage,
        }) +
        '\n\n',
    );
  chunk({ role: 'assistant', content: text });
  if (tool)
    chunk({
      tool_calls: [
        {
          index: 0,
          id: tool.id,
          type: 'function',
          function: { name: tool.name, arguments: JSON.stringify(tool.args) },
        },
      ],
    });
  chunk({}, tool ? 'tool_calls' : 'stop', {
    prompt_tokens: 20,
    completion_tokens: 5,
    total_tokens: 25,
    prompt_tokens_details: { cached_tokens: 7 },
  });
  res.end('data: [DONE]\n\n');
}
export function post(url: string, path: string, data: unknown, token = scope) {
  const body = JSON.stringify(data);
  return fetch(url + path, {
    method: 'POST',
    headers: { ...signHeaders(secret, token, 'POST', path, body), 'content-type': 'application/json' },
    body,
  });
}
