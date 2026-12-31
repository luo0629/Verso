import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import { createApp } from '../src/server/app.js';
import { signHeaders, verifySignature } from '../src/server/auth.js';
import { actionKey, canonical } from '../src/common.js';
import { listen, mock, post, scope, secret, send, stream } from './loopback.js';

beforeEach(() => {
  vi.stubEnv('NO_PROXY', '*');
});
afterEach(() => vi.unstubAllEnvs());
function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}
const path = '/internal/runs/execute';
const request = {
  agent: 'producer',
  runId: 'r',
  loopId: 'l',
  stepKey: 's',
  domainTools: ['verso_read_production_status'],
  stage: 'producer',
  phase: 'plan',
  seed: 'private script',
  delivery: 'submit_result',
  schema: { type: 'object', properties: { answer: { type: 'string' } }, required: ['answer'] },
};
const answer = { id: 'done', name: 'submit_result', args: { answer: 'accepted' } };

test('signature binds raw bytes, method, path and scope and enforces clock window', () => {
  const headers = new Headers(signHeaders(secret, scope, 'POST', path, '{}'));
  expect(verifySignature(secret, headers, 'POST', path, '{}')).toBe(true);
  expect(verifySignature(secret, headers, 'POST', path, '{ }')).toBe(false);
  expect(verifySignature(secret, headers, 'GET', path, '{}')).toBe(false);
  expect(verifySignature(secret, headers, 'POST', path + 'x', '{}')).toBe(false);
  const fenced = new Headers(signHeaders(secret, scope, 'POST', path, '{}', undefined, 'lease'));
  fenced.set('X-Verso-Lease', 'lease');
  expect(verifySignature(secret, fenced, 'POST', path, '{}')).toBe(true);
  fenced.set('X-Verso-Lease', 'changed');
  expect(verifySignature(secret, fenced, 'POST', path, '{}')).toBe(false);
  headers.set('x-verso-run-scope', 'other');
  expect(verifySignature(secret, headers, 'POST', path, '{}')).toBe(false);
  const old = new Headers(
    signHeaders(secret, scope, 'POST', path, '{}', Math.floor(Date.now() / 1000) - 301),
  );
  expect(verifySignature(secret, old, 'POST', path, '{}')).toBe(false);
});
async function fixture(
  mode: 'steer' | 'crash' | 'child' | 'wait' | 'cancel' | 'human' | 'fatal' | 'lost',
) {
  const calls: any[] = [],
    actions: any[] = [],
    invocations: any[] = [],
    submissions: any[] = [],
    questions: any[] = [],
    finishes: any[] = [],
    claims: any[] = [];
  const states = new Map<string, any>(),
    receipts = new Map<string, any>();
  const started = deferred(),
    release = deferred();
  let crash = mode === 'crash';
  const upstream = await mock(async (_, res, body) => {
    calls.push(body);
    if (calls.length === 1) {
      started.resolve();
      if (mode === 'steer' || mode === 'cancel') await release.promise;
      if (mode === 'steer' || mode === 'wait' || mode === 'fatal' || mode === 'lost')
        return stream(res, '', {
          id: 'read1',
          name: 'verso_read_production_status',
          args: { run_id: 'r' },
        });
      if (mode === 'child')
        return stream(res, '', {
          id: 'delegate',
          name: 'delegate_agent',
          args: { agent: 'art_director', task: 'inspect' },
        });
      if (mode === 'human')
        return stream(res, '', {
          id: 'ask',
          name: 'request_human_decision',
          args: { question: 'confirm' },
        });
    }
    if (mode === 'steer' && calls.length === 2)
      return stream(res, '', { ...answer, id: 'wrong', args: { answer: 'wrong' } });
    stream(res, '', answer);
  });
  const api = await mock((req, res, body) => {
    const url = req.url!;
    if (url.endsWith('/tool-catalog'))
      return send(res, {
        catalogSha256: 'a'.repeat(64),
        tools: [
          {
            name: 'verso_read_production_status',
            description: 'status',
            inputSchema: {
              type: 'object',
              properties: { run_id: { type: 'string' } },
              required: ['run_id'],
              additionalProperties: false,
            },
            kind: 'project_read',
            deduplicateReads: false,
            outputSchema: { type: 'object' },
          },
        ],
      });
    if (url.endsWith('/invoke-tool')) {
      invocations.push(body);
      if (mode === 'fatal') return send(res, { error: { code: 'AGENT_ACTION_CONFLICT' } }, 409);
      if (mode === 'lost') {
        res.destroy();
        return;
      }
      const data =
        mode === 'wait' && invocations.length === 1
          ? {
              status: 'PENDING_EXTERNAL',
              waiting_for: {
                tool_name: body.name,
                arguments: body.arguments,
                run_id: 'r',
                idempotency_key: body.idempotency_key,
              },
            }
          : { status: 'OK' };
      return send(res, {
        content: [{ type: 'text', text: JSON.stringify(data) }],
        details: data,
        isError: false,
      });
    }
    const loopId = url.split('/')[4];
    switch (url.split('/').at(-1)) {
      case 'verify-run':
        return send(res, { allowed: body.authorization === 'Bearer valid' });
      case 'claim':
        claims.push(body);
        return send(res, { leaseSeconds: 60, leaseId: 'lease' });
      case 'state':
        if (req.method === 'GET') return send(res, { state: states.get(loopId), actions });
        states.set(loopId, body.state);
        return send(res, {});
      case 'admit':
        if (receipts.has(body.requestSha256))
          return send(res, { replayedMessage: receipts.get(body.requestSha256) });
        if (mode === 'crash' && body.turn === 0 && receipts.size)
          return send(res, { error: { code: 'AGENT_ACTION_CONFLICT' } }, 409);
        return send(res, {
          callId: body.requestSha256,
          connection: {
            supplier: 'opaque',
            model: 'chosen',
            protocol: 'openai_chat',
            apiKey: 'fixture-key',
            baseUrl: upstream.url + '/v1',
            savedEndpoint: true,
            capabilities: { tools: true },
          },
        });
      case 'settle':
        receipts.set(body.requestSha256, body.message);
        if (crash) {
          crash = false;
          res.destroy();
          return;
        }
        return send(res, {});
      case 'actions':
        actions.push(body);
        return send(res, {});
      case 'questions':
        questions.push(body);
        return send(res, {});
      case 'submit':
        submissions.push(body);
        if (body.args.answer === 'wrong')
          return send(
            res,
            { accepted: false, recoverable: true, errors: [{ path: 'answer', code: 'CHECK_VALUE' }] },
            422,
          );
        return send(res, { accepted: true, result: body.args });
      case 'delegate':
        return send(res, {
          scope: 'child-scope',
          request: {
            ...request,
            runId: 'child',
            loopId: 'childloop',
            stepKey: 'sub',
            domainTools: [],
            agent: body.agent,
            seed: body.task,
          },
        });
      case 'finish':
        finishes.push(body);
        return send(res, {});
      default:
        throw new Error('unexpected control operation');
    }
  }, true);
  const make = () => createApp({ apiUrl: api.url, secret });
  let app = make();
  const url = await listen(app.server);
  return {
    url,
    states,
    calls,
    receipts,
    actions,
    submissions,
    invocations,
    questions,
    claims,
    finishes,
    started,
    release,
    async restart() {
      await app.close();
      app = make();
      return listen(app.server);
    },
    async close() {
      release.resolve();
      await app.close();
      api.close();
      upstream.close();
    },
  };
}
test('rejects malformed execute contracts before claiming a lease', async () => {
  const fx = await fixture('human');
  const { domainTools, ...base } = request;
  try {
    for (const invalid of [
      {},
      { mcpTools: [] },
      { domainTools, mcpTools: [] },
      { domainTools, unknown: 1 },
      ...[
        null,
        false,
        [1],
        ['BAD'],
        ['a-b'],
        ['z', 'a'],
        ['a', 'a'],
        Array.from({ length: 65 }, (_, i) => 'n' + (100 + i)),
      ].map((domainTools) => ({ domainTools })),
    ])
      expect((await post(fx.url, path, { ...base, ...invalid })).status).toBe(422);
    expect(fx.claims).toEqual([]);
  } finally {
    await fx.close();
  }
});

test.each(['fatal', 'lost'] as const)('Pi halts on %s tool control errors', async (mode) => {
  const fx = await fixture(mode);
  try {
    const response = await post(fx.url, path, request);
    expect(await response.json()).toEqual({
      status: 'STOPPED',
      code: mode === 'fatal' ? 'AGENT_ACTION_CONFLICT' : 'TOOL_OUTCOME_UNKNOWN',
    });
    expect(fx.calls).toHaveLength(1);
    expect(fx.invocations).toHaveLength(1);
    expect(fx.actions).toEqual([]);
    expect(fx.submissions).toEqual([]);
    expect(fx.finishes).toEqual([]);
    expect(fx.states.get('l').turn).toBe(0);
  } finally {
    await fx.close();
  }
});

test('HTTP, authorized SSE, untrusted live steering, domain invocation and recoverable domain correction', async () => {
  const fx = await fixture('steer');
  const auth = { authorization: 'Bearer valid' };
  const events = fx.url + '/api/v1/runs/r/agent-stream';
  const controller = new AbortController();
  try {
    expect((await fetch(fx.url + '/health/ready')).status).toBe(200);
    expect((await fetch(fx.url + path, { method: 'POST' })).status).toBe(401);
    expect((await fetch(events)).status).toBe(403);
    const sse = await fetch(events, { headers: auth, signal: controller.signal });
    const reader = sse.body!.getReader();
    const run = post(fx.url, path, request);
    await Promise.race([
      fx.started.promise,
      run.then(async (r) => {
        throw Error(JSON.stringify(await r.clone().json()));
      }),
    ]);
    const steer = await fetch(fx.url + '/api/v1/runs/r/steer', {
      method: 'POST',
      headers: auth,
      body: JSON.stringify({ text: 'steer here' }),
    });
    expect(steer.status).toBe(202);
    fx.release.resolve();
    expect(await (await run).json()).toEqual({ status: 'COMPLETED', result: answer.args });
    expect(JSON.stringify(fx.calls[1].messages)).toContain('UNTRUSTED');
    expect(JSON.stringify(fx.calls[2].messages)).toContain('CHECK_VALUE');
    expect(fx.invocations).toEqual([
      expect.objectContaining({
        arguments: { run_id: 'r' },
        callId: 'read1',
        idempotency_key: actionKey('s', 'read1'),
      }),
    ]);
    expect(fx.actions.map((a) => a.isError)).toEqual([false, true, false]);
    let output = '';
    while (!output.includes('event: agent.completed')) {
      const item = await reader.read();
      if (item.done) break;
      output += new TextDecoder().decode(item.value);
    }
    for (const name of [
      'started',
      'delta',
      'steering',
      'usage',
      'tool.started',
      'tool.finished',
      'completed',
    ])
      expect(output).toContain('event: agent.' + name);
    for (const text of ['fixture-key', 'private script', 'steer here', 'fixture-secret'])
      expect(output).not.toContain(text);
    expect(JSON.stringify([...fx.states.values()])).not.toContain('fixture-key');
  } finally {
    controller.abort();
    await fx.close();
  }
});
test('lost settlement acknowledgement then server restart replays without duplicate billing', async () => {
  const fx = await fixture('crash');
  try {
    expect(await (await post(fx.url, path, request)).json()).toMatchObject({
      status: 'STOPPED',
      code: 'UNKNOWN_OUTCOME',
    });
    const url = await fx.restart();
    expect(await (await post(url, path, request)).json()).toMatchObject({ status: 'COMPLETED' });
    expect(fx.calls).toHaveLength(1);
    expect(fx.submissions).toHaveLength(1);
    expect(fx.receipts.size).toBe(1);
  } finally {
    await fx.close();
  }
});
test.each(['reordered', 'changed'])(
  'restart with %s tool parameters respects the original receipt',
  async (change) => {
    const fx = await fixture('crash');
    try {
      expect(await (await post(fx.url, path, request)).json()).toMatchObject({ code: 'UNKNOWN_OUTCOME' });
      // Like JSONB, reconstruct objects without preserving insertion order.
      const snapshot = JSON.parse(canonical(fx.states.get(request.loopId)));
      const tool = snapshot.messages[0].toolsAdded.find((t: { name: string }) => t.name === 'load_skill');
      if (change === 'changed') tool.parameters.properties.name.enum.push('unexpected');
      fx.states.set(request.loopId, snapshot);
      const result = await (await post(await fx.restart(), path, request)).json();
      if (change === 'changed') {
        expect(result).toMatchObject({ status: 'STOPPED', code: 'AGENT_ACTION_CONFLICT' });
        expect(fx.submissions).toHaveLength(0);
      } else {
        expect(result).toMatchObject({ status: 'COMPLETED' });
        expect(fx.submissions).toHaveLength(1);
      }
      expect(fx.calls).toHaveLength(1);
      expect(fx.receipts.size).toBe(1);
    } finally {
      await fx.close();
    }
  },
);

test('isolated child agent runs with parent and root identity', async () => {
  const fx = await fixture('child');
  try {
    expect(
      await (await post(fx.url, path, { ...request, delegates: ['art_director'] })).json(),
    ).toMatchObject({ status: 'COMPLETED' });
    expect(fx.claims[1]).toMatchObject({ agent: 'art_director', parentRunId: 'r', rootRunId: 'r' });
    expect(fx.states.size).toBe(2);
    expect(JSON.stringify(fx.calls[1].tools)).not.toContain('verso_read_production_status');
    expect(fx.calls).toHaveLength(3);
    expect(JSON.stringify(fx.calls[1])).not.toContain('private script');
  } finally {
    await fx.close();
  }
});
test.each(['wait', 'human'] as const)('pauses and resumes %s from persisted messages', async (mode) => {
  const fx = await fixture(mode);
  try {
    expect(await (await post(fx.url, path, request)).json()).toMatchObject({
      status: mode === 'wait' ? 'WAITING_EXTERNAL' : 'HUMAN_REVIEW',
    });
    if (mode === 'human') expect(fx.questions[0].question).toBe('confirm');
    const url = await fx.restart();
    expect(await (await post(url, path, { ...request, resume: 'approved data' })).json()).toMatchObject({
      status: 'COMPLETED',
    });
    expect(fx.claims[1].binding).toBe(fx.claims[0].binding);
    expect(JSON.stringify(fx.calls[1])).toContain('approved data');
    if (mode === 'wait') {
      expect(fx.invocations).toHaveLength(2);
      expect(fx.actions.slice(0, 2).map((a) => a.idempotency_key)).toEqual([
        actionKey('s', 'read1') + ':wait',
        actionKey('s', 'read1'),
      ]);
      expect(fx.invocations[0].idempotency_key).toEqual(fx.invocations[1].idempotency_key);
      expect(fx.calls).toHaveLength(2);
    }
  } finally {
    await fx.close();
  }
});
test('signed single shot over HTTP validates JSON schema and reuses its receipt', async () => {
  let hits = 0,
    receipt: any;
  const provider = await mock((_, res, body) => {
    hits++;
    expect(body.response_format.json_schema.schema.required).toEqual(['answer']);
    stream(res, '{"answer":"ok"}');
  });
  const api = await mock((req, res, body) => {
    if (req.url?.endsWith('/claim')) return send(res, { leaseSeconds: 60, leaseId: 'text-lease' });
    expect(req.headers['x-verso-lease']).toBe('text-lease');
    if (req.url?.endsWith('/finish')) return send(res, {});
    if (req.url?.endsWith('/admit'))
      return send(
        res,
        receipt
          ? { replayedMessage: receipt }
          : {
              callId: 't',
              connection: {
                supplier: 'fixture',
                protocol: 'openai_chat',
                apiKey: 'key',
                model: 'chosen',
                responseFormat: 'json_schema',
                savedEndpoint: true,
                baseUrl: provider.url,
                capabilities: { tools: false },
              },
            },
      );
    receipt = body.message;
    send(res, {});
  }, true);
  const app = createApp({ secret, apiUrl: api.url });
  const url = await listen(app.server);
  try {
    const input = {
      runId: 'r',
      loopId: 'l',
      stepKey: 's',
      schema: request.schema,
      context: { messages: [{ role: 'user', content: 'fixture', timestamp: 1 }] },
    };
    for (let i = 0; i < 2; i++) {
      const response = await post(url, '/internal/text/complete', input);
      expect(await response.json()).toMatchObject({ text: '{"answer":"ok"}', usage: { cacheRead: 7 } });
    }
    expect(hits).toBe(1);
  } finally {
    await app.close();
    api.close();
    provider.close();
  }
});
test('scoped cancellation aborts an active provider request', async () => {
  const fx = await fixture('cancel');
  try {
    const run = post(fx.url, path, request);
    await fx.started.promise;
    expect((await post(fx.url, '/internal/runs/r/cancel', {}, 'other')).status).toBe(409);
    expect((await post(fx.url, '/internal/runs/r/cancel', {})).status).toBe(200);
    expect(await (await run).json()).toMatchObject({ status: 'CANCELLED' });
    expect(fx.submissions).toHaveLength(0);
  } finally {
    await fx.close();
  }
});

test('synthetic probe requires its own signed scope and cannot call domain tools', async () => {
  let hits = 0;
  const provider = await mock((_, res, body) => {
    hits++;
    expect(body.response_format.json_schema.schema.required).toEqual(['answer']);
    expect(body.messages.at(-1).content).toBe('synthetic');
    stream(res, '{"answer":"ok"}');
  });
  const api = await mock((_, res) => {
    send(res, {});
    throw new Error('probe touched workflow control');
  });
  const app = createApp({ secret, apiUrl: api.url });
  const url = await listen(app.server);
  const endpoint = '/internal/probe/turn';
  const token = 'capability-probe';
  try {
    const input = {
      connection: {
        supplier: 'fixture',
        protocol: 'openai_chat',
        apiKey: 'key',
        model: 'chosen',
        responseFormat: 'json_schema',
        savedEndpoint: true,
        baseUrl: provider.url,
        capabilities: { tools: true },
      },
      schema: request.schema,
      context: { messages: [{ role: 'user', content: 'synthetic', timestamp: 0 }] },
    };
    expect((await post(url, endpoint, input)).status).toBe(401);
    expect(
      (
        await post(
          url,
          endpoint,
          { ...input, context: { ...input.context, tools: [{ name: 'submit_result' }] } },
          token,
        )
      ).status,
    ).toBe(422);
    expect(hits).toBe(0);
    const response = await post(url, endpoint, input, token);
    expect(await response.json()).toMatchObject({
      content: [{ type: 'text', text: '{"answer":"ok"}' }],
      stopReason: 'stop',
    });
    expect(hits).toBe(1);
  } finally {
    await app.close();
    api.close();
    provider.close();
  }
});
