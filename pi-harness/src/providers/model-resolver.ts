import {
  getCurrentTools,
  type Api,
  type Model,
  type ModelCost,
  type SimpleStreamOptions,
  type TranscriptContext,
} from '@earendil-works/pi-ai';
import { Failure, object, sha256, type Data } from '../common.js';
import { validateEndpoint } from './network-policy.js';

const protocols = {
  openai_chat: 'openai-completions',
  qwen_chat: 'openai-completions',
  openai_responses: 'openai-responses',
  gemini: 'google-generative-ai',
  anthropic: 'anthropic-messages',
} as const;
export interface Connection {
  protocol: keyof typeof protocols;
  supplier: string;
  model: string;
  baseUrl: string;
  apiKey: string;
  savedEndpoint?: boolean;
  capabilities: {
    tools: boolean;
    maxInputImages?: number;
    maxImageBytes?: number;
    maxTotalImageBytes?: number;
    reasoning?: boolean;
    contextWindow?: number;
    maxTokens?: number;
  };
  cost?: ModelCost;
  assistantFields?: string[];
  structuredWithVisualTools?: boolean;
  chatOptions?: Data;
  samplingParams?: Data;
  compat?: Model<Api>['compat'];
  responseFormat?: 'json_schema' | 'json_object' | 'prompt_json' | 'text';
  timeoutMs?: number;
}
export const placeholder: Model<Api> = {
  api: 'openai-completions',
  provider: 'verso',
  name: 'route',
  id: 'route',
  baseUrl: 'https://transport.invalid',
  input: ['text'],
  reasoning: false,
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
  contextWindow: 0,
  maxTokens: 4096,
};

export function resolveModel(c: Connection, context: TranscriptContext, schema?: Data) {
  const cap = c.capabilities;
  if (!Object.hasOwn(protocols, c.protocol) || !cap || !c.apiKey || !c.model || !c.supplier)
    throw new Failure('INVALID_CONNECTION');
  const tools = getCurrentTools(context.messages);
  if (tools.length && cap.tools !== true) throw new Failure('TOOLS_UNSUPPORTED');
  let count = 0,
    total = 0;
  const limits = [cap.maxInputImages, cap.maxImageBytes, cap.maxTotalImageBytes];
  if (limits.some((n) => n != null && (!Number.isSafeInteger(n) || n < 0)))
    throw new Failure('INVALID_CAPABILITIES');
  for (const msg of context.messages) {
    if (typeof msg.content === 'string') continue;
    for (const part of msg.content) {
      if (part.type !== 'image') continue;
      if (!/^[a-z0-9+/]+={0,2}$/i.test(part.data)) throw new Failure('INVALID_IMAGE');
      const bytes = Buffer.from(part.data, 'base64').length;
      if (!bytes) throw new Failure('INVALID_IMAGE');
      total += bytes;
      if (
        ++count > (cap.maxInputImages ?? 0) ||
        bytes > (cap.maxImageBytes ?? Number.MAX_SAFE_INTEGER) ||
        total > (cap.maxTotalImageBytes ?? Number.MAX_SAFE_INTEGER)
      )
        throw new Failure('IMAGE_LIMIT');
    }
  }
  const api = protocols[c.protocol];
  if (!tools.length && c.responseFormat === 'json_schema' && !schema) throw new Failure('SCHEMA_REQUIRED');
  const model: Model<Api> = {
    ...placeholder,
    api,
    provider: c.supplier,
    id: c.model,
    name: c.model,
    baseUrl: validateEndpoint(c.baseUrl, { allowPrivate: c.savedEndpoint === true }),
    input: cap.maxInputImages ? ['text', 'image'] : ['text'],
    reasoning: cap.reasoning === true,
    contextWindow: cap.contextWindow ?? 0,
    maxTokens: cap.maxTokens ?? 4096,
    cost: c.cost ?? placeholder.cost,
    compat: c.compat,
    samplingParams: c.samplingParams,
  };
  const options: SimpleStreamOptions = {
    apiKey: c.apiKey,
    timeoutMs: c.timeoutMs ?? 120000,
    maxRetries: 0,
    transport: 'sse',
    samplingParams: c.samplingParams,
    env: {},
    onPayload(raw) {
      const payload: Data = { ...object(raw), ...c.chatOptions, model: c.model };
      if (api === 'openai-completions') {
        delete payload.max_tokens;
        delete payload.max_completion_tokens;
        // Only a declared protocol profile can authorize replay of opaque assistant fields.
        const history = context.messages.filter((m) => m.role === 'assistant');
        let index = 0;
        for (const entry of payload.messages as Data[]) {
          if (entry.role !== 'assistant') continue;
          const original = history[index++] as unknown as Data;
          const fields = object(original?.providerContext);
          if (entry.tool_calls) entry.content = null;
          for (const field of ['content', 'reasoning_content', 'encrypted_content', 'reasoning_details']) {
            if (field !== 'content') delete entry[field];
            if (c.assistantFields?.includes(field) && fields[field] != null) entry[field] = fields[field];
          }
        }
      }
      if (api === 'google-generative-ai') {
        // Carry exact native function call IDs and signatures even for opaque model identities.
        const calls = context.messages.flatMap((m) =>
          m.role === 'assistant' ? m.content.filter((p) => p.type === 'toolCall') : [],
        );
        const replies = context.messages.filter((m) => m.role === 'toolResult');
        for (const content of (payload.contents as Data[]) ?? []) {
          for (const part of (content.parts as Data[]) ?? []) {
            if (part.functionCall) {
              const call = calls.shift();
              if (call) {
                object(part.functionCall).id = call.id;
                if (call.thoughtSignature) part.thoughtSignature = call.thoughtSignature;
              }
            } else if (part.functionResponse) {
              const reply = replies.shift();
              if (reply) object(part.functionResponse).id = reply.toolCallId;
            }
          }
        }
        const config = object(payload.config);
        if (!cap.maxTokens) delete config.maxOutputTokens;
      }
      const format =
        count && tools.length && c.structuredWithVisualTools === false ? 'prompt_json' : c.responseFormat;
      if ((!tools.length || schema) && (format === 'json_schema' || format === 'json_object')) {
        const original = String(schema?.title ?? 'result');
        const title = original.replace(/[^A-Za-z0-9_-]/g, '_');
        const spec = {
          name: title.length > 64 ? title.slice(0, 47) + '_' + sha256(original).slice(0, 16) : title,
          schema,
          strict: true,
        };
        if (api === 'openai-completions')
          payload.response_format =
            format === 'json_schema' ? { type: format, json_schema: spec } : { type: format };
        if (api === 'openai-responses')
          payload.text = {
            ...object(payload.text),
            format: format === 'json_schema' ? { type: format, ...spec } : { type: format },
          };
        if (api === 'google-generative-ai')
          payload.config = {
            ...object(payload.config),
            responseMimeType: 'application/json',
            responseJsonSchema: format === 'json_schema' ? schema : undefined,
          };
        if (api === 'anthropic-messages' && schema)
          payload.output_config = { format: { type: 'json_schema', schema } };
      }
      return payload;
    },
  };
  return { model, options };
}
