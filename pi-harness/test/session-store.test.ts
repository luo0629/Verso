import { expect, test, vi } from 'vitest';
import { actionKey, Failure } from '../src/common.js';
import { SessionStore } from '../src/runtime/session-store.js';
import { mock, scope, secret, send } from './loopback.js';

const catalog = { catalogSha256: 'a'.repeat(64), tools: [] };
const result = { content: [{ type: 'text', text: '{}' }], details: {}, isError: false };
const payload = {
  name: 'read',
  callId: 'a|b',
  arguments: { n: 1 },
  idempotency_key: actionKey('s', 'a|b'),
};

test('signs fixed operations, fences other destinations and separates request deadlines', async () => {
  const timeout = vi.spyOn(AbortSignal, 'timeout');
  const api = await mock((req, res, body) => {
    expect(req.headers['x-verso-lease']).toBe('lease');
    expect(req.method).toBe('POST');
    const envelope = { loopId: 'l', leaseId: 'lease' };
    if (req.url === '/internal/harness/loops/l/tool-catalog') {
      expect(body).toEqual(envelope);
      return send(res, catalog);
    }
    expect(req.url).toBe('/internal/harness/loops/l/invoke-tool');
    expect(body).toEqual({ ...payload, ...envelope });
    send(res, result);
  }, true);
  try {
    const store = new SessionStore(api.url, secret, scope, 'l', 'lease');
    const { signal } = new AbortController();
    expect(await store.toolCatalog(signal)).toEqual(catalog);
    expect(await store.invokeTool(payload, signal)).toEqual(result);
    expect(timeout).toHaveBeenCalledWith(10000);
    expect(timeout).toHaveBeenCalledWith(30000);
    for (const url of [
      api.url + '/internal/mcp',
      api.url + '/internal/harness/../other',
      'https://other.invalid/internal/harness/a',
    ])
      await expect(store.signedFetch(url)).rejects.toThrow('INVALID_CONTROL_TARGET');
  } finally {
    timeout.mockRestore();
    api.close();
  }
});

test('rejects malformed catalogs and never invents an outcome from a damaged reply', async () => {
  const store = new SessionStore('http://localhost', secret, scope, 'l', 'lease');
  const fetch = vi.spyOn(store, 'signedFetch');
  const { signal } = new AbortController();
  const tool = {
    name: 'a',
    description: 'read',
    inputSchema: { type: 'object' },
    kind: 'domain_action',
    deduplicateReads: false,
  };
  for (const value of [
    [],
    null,
    { ...catalog, extra: 1 },
    { ...catalog, catalogSha256: 'bad' },
    ...[
      [{ ...tool, kind: 'project_read' }],
      [{ ...tool, deduplicateReads: 1 }],
      [{ ...tool, other: 0 }],
      [{ ...tool, name: 'b' }, tool],
      [{ ...tool, inputSchema: [] }],
    ].map((tools) => ({ ...catalog, tools })),
  ]) {
    fetch.mockResolvedValueOnce(Response.json(value));
    await expect(store.toolCatalog(signal)).rejects.toThrow('INVALID_TOOL_CATALOG');
  }
  for (const value of [
    null,
    {},
    { ...result, isError: 0 },
    { ...result, details: [] },
    { ...result, content: [] },
    { ...result, content: [{ type: 'text', text: 'plain' }] },
    { ...result, content: [...result.content, { type: 'image', data: 'YQ==', mimeType: 'image/png' }] },
    { ...result, details: { status: 'PENDING_EXTERNAL' } },
    { ...result, extra: true },
  ]) {
    fetch.mockResolvedValueOnce(Response.json(value));
    await expect(store.invokeTool(payload, signal)).rejects.toThrow('TOOL_OUTCOME_UNKNOWN');
  }
  fetch
    .mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce(Response.json({}, { status: 503 }));
  for (let i = 0; i < 2; i++)
    await expect(store.invokeTool(payload, signal)).rejects.toThrow('TOOL_OUTCOME_UNKNOWN');
  for (const status of [401, 403, 409, 422]) {
    fetch.mockResolvedValueOnce(Response.json({ error: { code: 'AGENT_ACTION_CONFLICT' } }, { status }));
    await expect(store.invokeTool(payload, signal)).rejects.toMatchObject({
      status,
      code: 'AGENT_ACTION_CONFLICT',
    });
  }
});

test('invocation timeout leaves the result unknown and does not block later operations', async () => {
  const store = new SessionStore('http://localhost', secret, scope, 'l', 'lease');
  const timeout = new AbortController();
  const timer = vi.spyOn(AbortSignal, 'timeout').mockReturnValueOnce(timeout.signal);
  vi.spyOn(store, 'signedFetch')
    .mockImplementationOnce(
      (_, init) =>
        new Promise((_, reject) =>
          init!.signal!.addEventListener('abort', () => reject(init!.signal!.reason)),
        ),
    )
    .mockResolvedValueOnce(Response.json({ valid: true }));
  try {
    const pending = store.invokeTool(payload, new AbortController().signal);
    timeout.abort(new DOMException('late', 'TimeoutError'));
    await expect(pending).rejects.toThrow('TOOL_OUTCOME_UNKNOWN');
    expect(await store.heartbeat()).toEqual({ valid: true });
  } finally {
    timer.mockRestore();
  }
});

test('run cancellation aborts a slow invocation without poisoning heartbeat or settlement', async () => {
  const controller = new AbortController();
  const store = new SessionStore('http://localhost', secret, scope, 'l', 'lease');
  vi.spyOn(store, 'signedFetch')
    .mockImplementationOnce(
      (_, init) =>
        new Promise((_, reject) =>
          init!.signal!.addEventListener('abort', () => reject(init!.signal!.reason)),
        ),
    )
    .mockResolvedValueOnce(Response.json({ valid: true }))
    .mockResolvedValueOnce(new Response(null, { status: 204 }));
  const pending = store.invokeTool(payload, controller.signal);
  controller.abort(new Failure('LEASE_LOST'));
  await expect(pending).rejects.toThrow('LEASE_LOST');
  expect(await store.heartbeat()).toEqual({ valid: true });
  await store.settleModelCall({});
});
