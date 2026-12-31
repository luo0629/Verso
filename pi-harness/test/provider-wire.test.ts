import { afterAll, beforeAll, test, vi, expect } from 'vitest';
import { completeSingleShotText, probeTurn } from '../src/providers/pi-ai-adapter.js';
import { closeTransports } from '../src/providers/network-policy.js';
import { mock } from './loopback.js';

beforeAll(() => {
  vi.stubEnv('NO_PROXY', '*');
});
afterAll(async () => {
  vi.unstubAllEnvs();
  await closeTransports();
});
test('responses streams preserve the entire composite tool call ID', async () => {
  const item = {
    type: 'function_call',
    id: 'fc_' + 'i'.repeat(250),
    call_id: 'call_' + 'c'.repeat(253),
    name: 'probe_receipt',
    arguments: '{}',
  };
  const api = await mock((_, res) => {
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    const event = (type: string, data: object) =>
      res.write('event: ' + type + '\ndata: ' + JSON.stringify({ type, ...data }) + '\n\n');
    event('response.created', {
      response: { id: 'resp_1', model: 'chosen', status: 'in_progress', output: [] },
    });
    event('response.output_item.added', { output_index: 0, item: { ...item, arguments: '' } });
    event('response.function_call_arguments.delta', { output_index: 0, item_id: item.id, delta: '{}' });
    event('response.output_item.done', { output_index: 0, item });
    event('response.completed', {
      response: {
        id: 'resp_1',
        model: 'chosen',
        status: 'completed',
        usage: { input_tokens: 3, output_tokens: 1, total_tokens: 4 },
      },
    });
    res.end();
  });
  try {
    const result = await probeTurn(
      {
        connection: {
          protocol: 'openai_responses',
          apiKey: 'fixture',
          supplier: 'opaque',
          model: 'chosen',
          baseUrl: api.url,
          savedEndpoint: true,
          capabilities: { tools: true },
        },
        context: {
          messages: [{ role: 'user', content: 'seed', timestamp: 1 }],
          tools: [
            { name: item.name, description: 'probe', parameters: { type: 'object', properties: {} } },
          ],
        },
      },
      new AbortController().signal,
    );
    expect(result.content).toContainEqual(
      expect.objectContaining({
        type: 'toolCall',
        id: item.call_id + '|' + item.id,
        name: item.name,
      }),
    );
  } finally {
    api.close();
  }
});

test.each(['anthropic', 'gemini', 'openai_responses', 'qwen_chat'] as const)(
  'real %s stream uses explicit route and wire model',
  async (protocol) => {
    const targets: string[] = [];
    const api = await mock((req, res, body) => {
      targets.push(req.url!);
      if (protocol === 'qwen_chat') {
        expect(body.model).toBe('my-model');
        expect(req.url).toBe('/services/aigc/text-generation/generation');
        expect(body.parameters.enable_thinking).toBe(false);
        res.setHeader('content-type', 'application/json');
        res.end(
          JSON.stringify({
            output: {
              choices: [{ message: { role: 'assistant', content: 'ok' }, finish_reason: 'stop' }],
            },
          }),
        );
        return;
      }
      res.writeHead(200, { 'Content-Type': 'text/event-stream' });
      if (protocol === 'gemini') {
        expect(req.url).toContain('my-model:streamGenerateContent?alt=sse');
        res.end(
          'data: ' +
            JSON.stringify({
              candidates: [
                { index: 0, content: { role: 'model', parts: [{ text: 'ok' }] }, finishReason: 'STOP' },
              ],
              usageMetadata: { promptTokenCount: 3, candidatesTokenCount: 1, totalTokenCount: 4 },
            }) +
            '\n\n',
        );
        return;
      }
      expect(body.model).toBe('my-model');
      const event = (type: string, data: object) =>
        res.write('event: ' + type + '\ndata: ' + JSON.stringify({ type, ...data }) + '\n\n');
      if (protocol === 'anthropic') {
        expect(req.url).toBe('/v1/messages?beta=true');
        event('message_start', {
          message: {
            id: 'm',
            model: 'my-model',
            role: 'assistant',
            type: 'message',
            content: [],
            usage: {
              input_tokens: 4,
              cache_creation_input_tokens: 11,
              cache_read_input_tokens: 8,
              output_tokens: 0,
            },
          },
        });
        event('content_block_start', { index: 0, content_block: { type: 'text', text: '' } });
        event('content_block_delta', { index: 0, delta: { type: 'text_delta', text: 'ok' } });
        event('content_block_stop', { index: 0 });
        event('message_delta', { delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 1 } });
        event('message_stop', {});
      } else {
        const item = { id: 'msg_1', type: 'message', role: 'assistant', content: [] };
        const part = { type: 'output_text', text: 'ok', annotations: [] };
        event('response.created', {
          response: { id: 'resp_1', model: 'my-model', status: 'in_progress', output: [] },
        });
        event('response.output_item.added', { output_index: 0, item });
        event('response.content_part.added', {
          output_index: 0,
          content_index: 0,
          part: { ...part, text: '' },
        });
        event('response.output_text.delta', { output_index: 0, content_index: 0, delta: 'ok' });
        event('response.output_item.done', { output_index: 0, item: { ...item, content: [part] } });
        event('response.completed', {
          response: {
            id: 'resp_1',
            model: 'my-model',
            status: 'completed',
            usage: { input_tokens: 3, output_tokens: 1, total_tokens: 4 },
          },
        });
      }
      res.end();
    });
    const settleModelCall = vi.fn();
    try {
      const result = await completeSingleShotText(
        {
          runId: 'r',
          loopId: 'l',
          stepKey: 'k',
          context: { messages: [{ role: 'user', content: 'seed', timestamp: 1 }] },
        },
        {
          admitModelCall: async () => ({
            callId: 'a',
            connection: {
              protocol,
              apiKey: 'synthetic',
              supplier: 'any',
              model: 'my-model',
              baseUrl: api.url,
              savedEndpoint: true,
              capabilities: { tools: false },
            },
          }),
          settleModelCall,
        },
      );
      expect(targets).toHaveLength(1);
      expect(result.text).toBe('ok');
      if (protocol === 'anthropic')
        expect(result.usage).toMatchObject({ cacheRead: 8, cacheWrite: 11, totalTokens: 24 });
      expect(settleModelCall.mock.calls[0][0].usage).toEqual(result.usage);
    } finally {
      api.close();
    }
  },
);
