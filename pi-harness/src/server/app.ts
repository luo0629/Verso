import { createServer, type IncomingMessage, type ServerResponse } from 'node:http';
import { startLease } from '../runtime/lease.js';
import { canonical, Failure, identifier, safeCode, sha256 } from '../common.js';
import { completeSingleShotText, probeTurn } from '../providers/pi-ai-adapter.js';
import { closeTransports } from '../providers/network-policy.js';
import { VersoPiHarness } from '../runtime/harness.js';
import { verifySignature } from './auth.js';
import { EventBroker } from './sse-broker.js';

async function read(req: IncomingMessage) {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    if ((size += chunk.length) > 32 * 1024 * 1024) throw new Failure('BODY_TOO_LARGE', 413);
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}
function json(res: ServerResponse, status: number, data: unknown) {
  res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(data));
}
function decode(body: Buffer) {
  try {
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(body) || '{}');
  } catch {
    throw new Failure('INVALID_JSON', 400);
  }
}

export function createApp(config: { apiUrl: string; secret: string; redisUrl?: string }) {
  if (!config.secret || !/^https?:$/.test(new URL(config.apiUrl).protocol))
    throw new Failure('INVALID_CONFIG');
  const broker = new EventBroker(config.redisUrl);
  const harness = new VersoPiHarness(config.apiUrl.replace(/\/+$/, ''), config.secret, broker);
  const shutdown = new AbortController();
  const streams = new Set<ServerResponse>();
  async function route(req: IncomingMessage, res: ServerResponse) {
    const path = req.url ?? '';
    if (req.method === 'GET' && path === '/health/live') return json(res, 200, { live: true });
    if (req.method === 'GET' && path === '/health/ready') {
      const ready = broker.ready && !shutdown.signal.aborted;
      return json(res, ready ? 200 : 503, { ready });
    }
    if (shutdown.signal.aborted) throw new Failure('SHUTDOWN', 503);
    if (req.method === 'POST' && path.startsWith('/internal/')) {
      const body = await read(req);
      const headers = new Headers();
      for (const [key, value] of Object.entries(req.headers))
        if (typeof value === 'string') headers.set(key, value);
      if (!verifySignature(config.secret, headers, 'POST', path, body))
        throw new Failure('UNAUTHORIZED', 401);
      const scope = headers.get('x-verso-run-scope')!;
      const data = decode(body);
      if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Failure('INVALID_REQUEST');
      if (path === '/internal/probe/turn') {
        if (scope !== 'capability-probe') throw new Failure('UNAUTHORIZED', 401);
        return json(res, 200, await probeTurn(data, shutdown.signal));
      }
      if (path === '/internal/runs/execute') return json(res, 200, await harness.execute(data, scope));
      if (path === '/internal/text/complete') {
        identifier(data.runId);
        if (!data.stepKey || !Array.isArray(data.context?.messages)) throw new Failure('INVALID_REQUEST');
        const store = harness.store(scope, data.loopId);
        const controller = new AbortController();
        const { leaseSeconds } = await store.claim({
          runId: data.runId,
          stepKey: data.stepKey,
          text: true,
          parentRunId: data.parentRunId,
          rootRunId: data.rootRunId,
          binding: sha256(canonical(data)),
        });
        const lease = startLease(leaseSeconds, () => store.heartbeat(), controller);
        try {
          const signal = AbortSignal.any([shutdown.signal, controller.signal]);
          const result = await completeSingleShotText({ ...data, signal }, store);
          signal.throwIfAborted();
          await store.finishLoop({ status: 'COMPLETED' });
          return json(res, 200, result);
        } catch (error) {
          if (lease.active()) await store.finishLoop({ status: 'STOPPED', code: safeCode(error) }).catch(() => {});
          throw error;
        } finally {
          lease.close();
        }
      }
      const cancel = /^\/internal\/runs\/([^/]+)\/cancel$/.exec(path);
      if (cancel) {
        harness.cancel(identifier(cancel[1]), scope);
        return json(res, 200, { cancelled: true });
      }
    }
    const match = /^\/api\/v1\/runs\/([^/]+)\/(agent-stream|steer)$/.exec(path);
    if (!match || req.method !== (match[2] === 'steer' ? 'POST' : 'GET')) throw new Failure('NOT_FOUND', 404);
    const runId = identifier(match[1]);
    const auth = await harness.store(runId, runId).verifyRun({
      runId,
      action: match[2],
      authorization: req.headers.authorization,
      cookie: req.headers.cookie,
      origin: req.headers.origin,
      csrf: req.headers['x-csrf-token'],
    });
    if (auth.allowed !== true) throw new Failure('FORBIDDEN', 403);
    if (match[2] === 'steer') {
      const { text } = decode(await read(req));
      if (typeof text !== 'string' || !text.trim() || Buffer.byteLength(text) > 16384)
        throw new Failure('INVALID_GUIDANCE');
      harness.steer(runId, text);
      return json(res, 202, { queued: true });
    }
    if (res.destroyed) return;
    res.writeHead(200, {
      'Content-Type': 'text/event-stream',
      'Cache-Control': 'no-store',
      'X-Accel-Buffering': 'no',
    });
    res.write(': connected\n\n');
    streams.add(res);
    const unsubscribe = broker.subscribe(runId, (event) => {
      if (
        !res.write(
          'id: ' + event.id + '\nevent: ' + event.type + '\ndata: ' + JSON.stringify(event.data) + '\n\n',
        )
      )
        res.end();
    });
    const ping = setInterval(() => res.write(': ping\n\n'), 15000);
    res.on('close', () => {
      clearInterval(ping);
      unsubscribe();
      streams.delete(res);
    });
  }
  const server = createServer((req, res) => {
    void route(req, res).catch((error) => {
      if (!res.headersSent)
        json(res, error instanceof Failure ? error.status : 500, { code: safeCode(error) });
      else res.end();
    });
  });
  return {
    server,
    harness,
    broker,
    async close() {
      shutdown.abort();
      const drained = new Promise<void>((resolve) => server.close(() => resolve()));
      for (const stream of streams) stream.end();
      await harness.close();
      await drained;
      broker.close();
      await closeTransports();
    },
  };
}
