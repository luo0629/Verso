import { afterAll, beforeAll, expect, test, vi } from 'vitest';
import { normalizeContext } from '@earendil-works/pi-ai';
import {
  completeSingleShotText,
  contextHash,
  createVersoStreamFn,
} from '../src/providers/pi-ai-adapter.js';
import { placeholder, resolveModel, type Connection } from '../src/providers/model-resolver.js';
import { closeTransports } from '../src/providers/network-policy.js';
import { SessionStore } from '../src/runtime/session-store.js';
import { mock, scope, secret, send, stream } from './loopback.js';

beforeAll(() => vi.stubEnv('NO_PROXY', '*'));
afterAll(async () => {
  vi.unstubAllEnvs();
  await closeTransports();
});
const req = { runId: 'r', loopId: 'l', stepKey: 'one' };
const context = normalizeContext({ messages: [{ role: 'user', content: 'fixture', timestamp: 1 }] });
const config: Connection = {
  protocol: 'openai_chat',
  baseUrl: 'https://relay.example',
  apiKey: 'fake-key',
  model: 'chosen',
  supplier: 'opaque',
  capabilities: { tools: false },
  savedEndpoint: true,
};
test.each([
  ['gemini', 'google-generative-ai'],
  ['anthropic', 'anthropic-messages'],
  ['openai_responses', 'openai-responses'],
  ['qwen_chat', 'openai-completions'],
  ['openai_chat', 'openai-completions'],
] as const)('maps %s explicitly', (protocol, api) => {
  const { model } = resolveModel({ ...config, protocol }, context);
  expect(model).toMatchObject({ api, reasoning: false, input: ['text'] });
  expect(contextHash(context)).toEqual(
    contextHash(normalizeContext({ messages: [{ ...context.messages[0], timestamp: 4 }] })),
  );
});
test('requires tools and image count, per-image and total byte grants', () => {
  expect(() =>
    resolveModel(
      config,
      normalizeContext({ tools: [{ name: 'x', description: 'x', parameters: {} }], messages: [] }),
    ),
  ).toThrow('TOOLS_UNSUPPORTED');
  const img = { type: 'image' as const, data: 'YWJj', mimeType: 'image/png' };
  const vision = normalizeContext({ messages: [{ role: 'user', content: [img, img], timestamp: 0 }] });
  for (const [maxInputImages, maxImageBytes, maxTotalImageBytes] of [
    [1, 3, 6],
    [2, 2, 6],
    [2, 3, 5],
  ])
    expect(() =>
      resolveModel(
        { ...config, capabilities: { tools: true, maxInputImages, maxImageBytes, maxTotalImageBytes } },
        vision,
      ),
    ).toThrow('IMAGE_LIMIT');
});
test('signed admission, native SSE, exact usage, replay, and single-shot structured output', async () => {
  const calls: any[] = [],
    settled: any[] = [],
    events: any[] = [];
  const upstream = await mock((request, res, body) => {
    expect(request.url).toBe('/v1/chat/completions');
    expect(request.headers.authorization).toBe('Bearer fake-key');
    calls.push(body);
    stream(res, '{"ok":true}');
  });
  let replay = false;
  const control = await mock((request, res, body) => {
    if (request.url?.endsWith('/admit'))
      return send(
        res,
        replay
          ? { replayedMessage: settled[0].message }
          : {
              callId: 'one',
              connection: {
                ...config,
                baseUrl: upstream.url + '/v1',
                chatOptions: { thinking: { type: 'disabled' } },
                samplingParams: { temperature: 0.25 },
                responseFormat: 'json_object',
              },
            },
      );
    settled.push(body);
    send(res, {});
  }, true);
  try {
    const api = new SessionStore(control.url, secret, scope, 'l');
    const run = createVersoStreamFn({ ...req, controlApi: api, emit: (...args) => events.push(args) });
    const first = await (await run(placeholder, context)).result();
    expect(first.stopReason).toBe('stop');
    expect(calls[0]).toMatchObject({
      model: 'chosen',
      stream: true,
      thinking: { type: 'disabled' },
      temperature: 0.25,
      response_format: { type: 'json_object' },
    });
    expect(first.usage).toMatchObject({
      cacheRead: 7,
      cacheWrite: 0,
      input: 13,
      output: 5,
      totalTokens: 25,
    });
    expect(settled[0].usage).toEqual(first.usage);
    expect(JSON.stringify([events, settled])).not.toContain('fake-key');
    expect(events).toContainEqual(['agent.delta', expect.objectContaining({ kind: 'text_delta' })]);
    replay = true;
    expect(await (await run(placeholder, context)).result()).toEqual(first);
    expect(calls).toHaveLength(1);
    expect(settled).toHaveLength(1);
    replay = false;
    expect(
      await completeSingleShotText({ ...req, context, schema: { type: 'object', required: ['ok'] } }, api),
    ).toMatchObject({ text: '{"ok":true}' });
    expect(calls).toHaveLength(2);
    expect(settled).toHaveLength(2);
  } finally {
    control.close();
    upstream.close();
  }
});
test('does not retry ambiguous upstream failure and settles as unknown', async () => {
  let hits = 0;
  const upstream = await mock((_, res) => {
    hits++;
    res.destroy();
  });
  const settleModelCall = vi.fn();
  try {
    const controlApi = {
      admitModelCall: async () => ({ callId: 'x', connection: { ...config, baseUrl: upstream.url } }),
      settleModelCall,
    };
    await expect(completeSingleShotText({ ...req, context }, controlApi)).rejects.toThrow(
      'UNKNOWN_OUTCOME',
    );
    expect(hits).toBe(1);
    expect(settleModelCall).toHaveBeenCalledWith(expect.objectContaining({ errorCode: 'UNKNOWN_OUTCOME' }));
  } finally {
    upstream.close();
  }
});
