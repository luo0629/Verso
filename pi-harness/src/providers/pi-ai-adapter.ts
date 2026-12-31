import type { StreamFn } from '@earendil-works/pi-agent-core';
import {
  createAssistantMessageEventStream,
  getCurrentTools,
  type AssistantMessageEventStream,
  normalizeContext,
  type AssistantMessage,
  type Context,
  type TranscriptContext,
  type Usage,
} from '@earendil-works/pi-ai';
import { streamSimple as chat } from '@earendil-works/pi-ai/api/openai-completions';
import { streamSimple as responses } from '@earendil-works/pi-ai/api/openai-responses';
import { streamSimple as gemini } from '@earendil-works/pi-ai/api/google-generative-ai';
import { streamSimple as anthropic } from '@earendil-works/pi-ai/api/anthropic-messages';
import { compile } from '@earendil-works/pi-schema';
import { canonical, Failure, object, sha256, type Data } from '../common.js';
import type { Gateway } from '../runtime/session-store.js';
import type { Emit } from '../server/sse-broker.js';
import { createSafeFetch } from './network-policy.js';
import { placeholder, resolveModel, type Connection } from './model-resolver.js';

const providers: Record<string, StreamFn> = {
  'openai-completions': chat as StreamFn,
  'openai-responses': responses as StreamFn,
  'google-generative-ai': gemini as StreamFn,
  'anthropic-messages': anthropic as StreamFn,
};
interface RequestScope {
  runId: string;
  loopId: string;
  stepKey: string;
  schema?: Data;
  signal?: AbortSignal;
}
interface Adapter extends RequestScope {
  controlApi: Gateway;
  emit?: Emit;
  turn?: number;
  diagnostics?: () => Data;
  correction?: (data: Data) => void;
}
export function contextHash(context: TranscriptContext, schema?: Data) {
  const messages = context.messages.map(({ timestamp, ...message }) => {
    if ('durationMs' in message) delete message.durationMs;
    return message;
  });
  return sha256(canonical({ messages, schema }));
}

const emptyUsage: Usage = {
  input: 0,
  output: 0,
  cacheRead: 0,
  cacheWrite: 0,
  totalTokens: 0,
  cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 },
};
function finish(out: AssistantMessageEventStream, message: AssistantMessage) {
  const reason = message.stopReason;
  if (reason === 'error' || reason === 'aborted') out.push({ type: 'error', reason, error: message });
  else if (reason !== 'pending') out.push({ type: 'done', reason, message });
  else throw new Failure('INVALID_RECEIPT');
  out.end(message);
}

export function createVersoStreamFn(ctx: Adapter): StreamFn {
  let turn = ctx.turn ?? 0;
  return async (_, context, opts) => {
    const signal = AbortSignal.any([ctx.signal, opts?.signal].filter((s): s is AbortSignal => !!s));
    signal.throwIfAborted();
    const request = {
      runId: ctx.runId,
      loopId: ctx.loopId,
      stepKey: ctx.stepKey,
      turn: turn++,
      requestSha256: contextHash(context, ctx.schema),
      diagnostics: ctx.diagnostics?.(),
    };
    const admission = await ctx.controlApi.admitModelCall(request);
    return dispatch(context, signal, admission, request, ctx);
  };
}

const balanceCodes = new Set([
  'credit_balance_exhausted',
  'insufficient_balance',
  'insufficientbalance',
  'balance_not_enough',
  'credit_balance_too_low',
  '1113',
  'arrearage',
  'accountoverdueerror',
  'prepaidquotaexhausted',
]);
const quotaCodes = new Set([
  'insufficient_quota',
  'quota_exceeded',
  'billing_hard_limit_reached',
  'organization_spend_limit_exceeded',
  'project_spend_limit_exceeded',
  'organization_usage_limit_exceeded',
]);

function accountRejection(status: number, body: Data) {
  if (![400, 402, 403, 429].includes(status)) return;
  const error = object(body.error ?? body);
  const codes = [error.code, error.type].map((code) => String(code).toLowerCase());
  if (codes.some((c) => balanceCodes.has(c))) return 'PROVIDER_INSUFFICIENT_BALANCE';
  if (codes.some((c) => quotaCodes.has(c))) return 'PROVIDER_QUOTA_EXHAUSTED';
}

export function gatewayError(code: string | undefined) {
  if (code === 'IMAGE_LIMIT') return 'GATEWAY_CAPABILITY_REJECTED';
  if (code === 'PROVIDER_INSUFFICIENT_BALANCE') return 'ACCOUNT_BALANCE_INSUFFICIENT';
  if (code === 'PROVIDER_QUOTA_EXHAUSTED') return 'GATEWAY_QUOTA_EXHAUSTED';
  if (code === 'PROVIDER_REJECTED') return 'GATEWAY_NOT_ACCEPTED';
  if (!code || !/^[A-Z_]{2,64}$/.test(code)) return 'AGENT_ERROR';
  return /^(PROVIDER_|MODEL_|INVALID_RESPONSE)/.test(code) ? 'GATEWAY_' + code : code;
}

export interface TextRequest extends RequestScope {
  context: Context;
}
export async function completeSingleShotText(req: TextRequest, controlApi: Gateway) {
  if (
    req.context.tools?.length ||
    req.context.messages.some((m) => m.role === 'system' && m.toolsAdded?.length)
  )
    throw new Failure('TEXT_TOOLS_DENIED');
  const stream = await createVersoStreamFn({
    runId: req.runId,
    loopId: req.loopId,
    stepKey: req.stepKey,
    schema: req.schema,
    signal: req.signal,
    controlApi,
  })(placeholder, normalizeContext(req.context));
  const message = await stream.result();
  if (message.stopReason !== 'stop') {
    const code = message.errorMessage;
    throw new Failure(gatewayError(code), 502);
  }
  const text = message.content.map((p) => (p.type === 'text' ? p.text : '')).join('');
  if (req.schema) {
    try {
      if (!compile(req.schema).check(JSON.parse(text))) throw new Error();
    } catch {
      throw new Failure('INVALID_RESPONSE', 502);
    }
  }
  return { text, usage: message.usage };
}

async function dispatch(
  context: TranscriptContext,
  signal: AbortSignal,
  admission: Awaited<ReturnType<Gateway['admitModelCall']>>,
  request: Data,
  ctx: Partial<Adapter> & { probe?: boolean },
) {
  const out = createAssistantMessageEventStream();
  if ('replayedCorrection' in admission) {
    ctx.correction?.(admission.replayedCorrection);
    finish(out, {
      role: 'assistant',
      api: placeholder.api,
      provider: 'verso',
      model: 'route',
      usage: emptyUsage,
      content: [],
      timestamp: Date.now(),
      stopReason: 'error',
      errorMessage: 'INVALID_RESPONSE',
    });
    return out;
  }
  if ('replayedMessage' in admission) {
    finish(out, admission.replayedMessage);
    ctx.emit?.('agent.usage', { usage: admission.replayedMessage.usage, replay: true });
    return out;
  }
  const { callId, connection } = admission;
  if (!callId || !connection) throw new Failure('INVALID_ADMISSION');
  async function run() {
    let sent = false,
      status: number | undefined,
      usage = emptyUsage,
      message: AssistantMessage | undefined,
      errorCode: string | undefined,
      diagnostic: string | undefined;
    try {
      const { model, options } = resolveModel(connection, context, ctx.schema);
      let inputContext = context;
      if (
        ctx.schema &&
        ((connection.protocol === 'qwen_chat' && connection.responseFormat === 'json_schema') ||
          connection.responseFormat === 'prompt_json' ||
          connection.responseFormat === 'json_object' ||
          (connection.structuredWithVisualTools === false &&
            getCurrentTools(context.messages).length &&
            context.messages.some(
              (m) => Array.isArray(m.content) && m.content.some((p) => p.type === 'image'),
            )))
      ) {
        const instruction = 'JSON Schema:\n' + canonical(ctx.schema);
        const [first, ...tail] = context.messages;
        inputContext = normalizeContext({
          messages:
            first?.role === 'system'
              ? [
                  {
                    ...first,
                    content:
                      connection.protocol === 'qwen_chat' && connection.responseFormat === 'json_schema'
                        ? instruction + '\n' + String(first.content)
                        : String(first.content) + '\n' + instruction,
                  },
                  ...tail,
                ]
              : [{ role: 'system', content: instruction, timestamp: 0 }, ...context.messages],
        });
      }
      const providerContext: Data = {};
      let reason: string | undefined;
      let refused = false;
      let malformedCall = false;
      let invalidInput = false,
        invalidOutput = false;
      const toolFragments = new Map<number, string>();
      const toolIds = new Map<string, number>();
      options.onProviderStreamEvent = (chunk) => {
        if (model.api !== 'openai-completions') return;
        const raw = object(chunk);
        if (raw.usage) {
          const u = object(raw.usage);
          invalidInput = !Number.isSafeInteger(u.prompt_tokens);
          invalidOutput = !Number.isSafeInteger(u.completion_tokens);
        }
        const choices = raw.choices;
        if (!Array.isArray(choices)) return;
        const choice = choices[0];
        if (choice?.finish_reason) reason = choice.finish_reason;
        const delta = choice?.delta;
        if (delta?.refusal) refused = true;
        for (const tool of delta?.tool_calls ?? []) {
          if (tool.id) {
            if (toolIds.has(tool.id) && toolIds.get(tool.id) !== tool.index) malformedCall = true;
            toolIds.set(tool.id, tool.index);
          }
          if (tool.function?.arguments !== undefined) {
            toolFragments.set(tool.index, (toolFragments.get(tool.index) ?? '') + tool.function.arguments);
          }
        }
        if (delta?.tool_calls?.some((c: Data) => c.type && c.type !== 'function')) malformedCall = true;
        for (const key of ['content', 'reasoning_content', 'encrypted_content', 'reasoning_details']) {
          if (!connection.assistantFields?.includes(key)) continue;
          if (typeof delta?.[key] === 'string')
            providerContext[key] = String(providerContext[key] ?? '') + delta[key];
          if (Array.isArray(delta?.[key])) providerContext[key] = delta[key];
        }
      };
      const safeFetch = createSafeFetch({
        allowPrivate: connection.savedEndpoint === true,
        timeoutMs: options.timeoutMs,
        origin: new URL(model.baseUrl).origin,
        streamQuery:
          model.api === 'google-generative-ai'
            ? '?alt=sse'
            : model.api === 'anthropic-messages'
              ? '?beta=true'
              : undefined,
      });
      // Pi applies heuristics to identifiers and URLs. Only the wire request sees the route.
      const opaque = {
        ...model,
        id: placeholder.id,
        name: placeholder.name,
        provider: placeholder.provider,
        baseUrl: placeholder.baseUrl,
      };
      const messages = inputContext.messages.map((m) =>
        m.role === 'assistant' ? { ...m, provider: opaque.provider, model: opaque.id } : m,
      );
      options.fetch = async (input, init) => {
        const url = new URL(input instanceof Request ? input.url : String(input));
        if (url.origin !== opaque.baseUrl || sent) throw new Failure('UNEXPECTED_DISPATCH');
        signal.throwIfAborted();
        sent = true;
        let target = model.baseUrl + url.pathname + url.search;
        const request =
          input instanceof Request
            ? { method: input.method, headers: input.headers, body: await input.arrayBuffer(), ...init }
            : { ...init };
        const headers = new Headers(request.headers);
        request.headers = headers;
        headers.set('accept-encoding', 'identity');
        if (connection.protocol === 'gemini') {
          const id = encodeURIComponent(model.id.replace(/^models\//, ''));
          target = model.baseUrl + '/models/' + id + ':streamGenerateContent?alt=sse';
        }
        if (connection.protocol === 'qwen_chat') {
          const payload = JSON.parse(
            typeof request.body === 'string' ? request.body : await new Response(request.body).text(),
          );
          const visual = payload.messages.some(
            (m: Data) => Array.isArray(m.content) && m.content.some((p) => p.type === 'image_url'),
          );
          target =
            model.baseUrl +
            '/services/aigc/' +
            (visual ? 'multimodal-generation' : 'text-generation') +
            '/generation';
          const messages = payload.messages.map((m: Data) => {
            const parts = Array.isArray(m.content) ? m.content : [{ text: m.content }];
            return visual
              ? {
                  ...m,
                  content: parts.map((p) => (p.image_url ? { image: p.image_url.url } : { text: p.text })),
                }
              : m;
          });
          const parameters = {
            result_format: 'message',
            enable_thinking: false,
            ...(payload.tools ? { tools: payload.tools } : {}),
            ...(payload.response_format ? { response_format: { type: 'json_object' } } : {}),
          };
          request.body = JSON.stringify({ model: model.id, input: { messages }, parameters });
        }
        const response = await safeFetch(target, request);
        status = response.status;
        if (!response.ok) {
          const raw = object(
            await response
              .clone()
              .json()
              .catch(() => null),
          );
          errorCode = accountRejection(status, raw);
          const tokens = object(raw.usage);
          if (typeof tokens.prompt_tokens === 'number' && typeof tokens.completion_tokens === 'number')
            usage = { ...emptyUsage, input: tokens.prompt_tokens, output: tokens.completion_tokens };
        }
        if (connection.protocol === 'qwen_chat' && response.ok) {
          const body = await response.json();
          const input = body.usage?.input_tokens,
            output = body.usage?.output_tokens;
          if (typeof input === 'number' && typeof output === 'number')
            usage = { ...emptyUsage, input, output };
          if (body.code || !body.output?.choices?.length) {
            errorCode = body.code === 'Arrearage' ? 'PROVIDER_INSUFFICIENT_BALANCE' : 'INVALID_RESPONSE';
            throw new Failure(errorCode);
          }
          const choices = body.output.choices.map(({ message, finish_reason }: any, index: number) => {
            if (Array.isArray(message.content))
              message.content = message.content.map((p: Data) => p.text).join('');
            message.tool_calls?.forEach((call: Data, i: number) => (call.index = i));
            return { delta: message, finish_reason, index };
          });
          const chunk = { choices, usage: { prompt_tokens: input, completion_tokens: output } };
          return new Response('data: ' + JSON.stringify(chunk) + '\n\ndata: [DONE]\n\n', {
            headers: { 'Content-Type': 'text/event-stream' },
          });
        }
        return response;
      };
      const stream = await providers[model.api](opaque, normalizeContext({ messages }), {
        ...options,
        signal,
      });
      for await (const event of stream) {
        if (event.type === 'error') {
          if (!usage.input && !usage.output) usage = event.error.usage;
          break;
        }
        if (event.type === 'done') {
          usage = event.message.usage;
          message = { ...event.message, provider: model.provider, model: model.id };
          if (message.stopReason === 'toolUse' && Object.keys(providerContext).length)
            Object.assign(message, { providerContext });
          delete message.diagnostics;
          delete message.errorMessage;
          break;
        }
        if ('delta' in event)
          ctx.emit?.('agent.delta', {
            kind: event.type,
            bytes: Buffer.byteLength(event.delta),
            index: event.contentIndex,
          });
        out.push(event);
      }
      for (const raw of toolFragments.values()) {
        try {
          const args = JSON.parse(raw);
          if (!args || Array.isArray(args) || typeof args !== 'object') malformedCall = true;
        } catch {
          malformedCall = true;
        }
      }
      if (invalidInput || invalidOutput) {
        usage = Object.assign(
          { ...usage },
          invalidInput ? { input: null } : {},
          invalidOutput ? { output: null } : {},
        );
        if (message) message.usage = usage;
      }
      if (refused || reason === 'content_filter') errorCode = 'MODEL_REFUSED';
      else if (message?.stopReason === 'length') errorCode = 'MODEL_TRUNCATED';
      else if (!errorCode && !message && status === 200 && (usage.input || usage.output)) {
        errorCode = 'INVALID_RESPONSE';
        diagnostic = 'CHAT_ENVELOPE';
      }
      if (message) {
        const calls = message.content.filter((p) => p.type === 'toolCall');
        const allowed = new Set(getCurrentTools(context.messages).map((t) => t.name));
        const used = new Set(
          context.messages.flatMap((m) =>
            m.role === 'assistant' ? m.content.flatMap((p) => (p.type === 'toolCall' ? [p.id] : [])) : [],
          ),
        );
        if (
          malformedCall ||
          calls.length > 0 !== (message.stopReason === 'toolUse') ||
          calls.some((c) => {
            if (typeof c.id !== 'string' || !/^[!-~]{1,512}$/.test(c.id) || used.has(c.id) || !allowed.has(c.name)) return true;
            used.add(c.id);
            return false;
          })
        ) {
          errorCode = 'INVALID_RESPONSE';
          diagnostic = 'TOOL_CALLS';
        }
        if (allowed.size && !calls.length && !ctx.probe && !errorCode) {
          errorCode = 'INVALID_RESPONSE';
          diagnostic = 'FINAL_JSON';
        }
        if (ctx.schema && !ctx.probe && !calls.length) {
          const text = message.content.map((p) => (p.type === 'text' ? p.text : '')).join('');
          try {
            if (!compile(ctx.schema).check(JSON.parse(text))) errorCode ??= 'INVALID_RESPONSE';
          } catch {
            errorCode ??= 'INVALID_RESPONSE';
          }
        }
      }
      if (errorCode) message = undefined;
      if (!message && !errorCode) throw new Failure('PROVIDER_ERROR');
    } catch (error) {
      const codes: Record<number, string> = {
        401: 'PROVIDER_AUTHENTICATION_FAILED',
        402: 'PROVIDER_INSUFFICIENT_BALANCE',
        403: 'PROVIDER_ACCESS_DENIED',
        429: 'PROVIDER_RATE_LIMITED',
      };
      if (errorCode) {
        /* An explicit protocol rejection takes precedence. */
      } else if (status && codes[status]) errorCode = codes[status];
      else if (status && [400, 404, 422].includes(status)) errorCode = 'PROVIDER_REJECTED';
      else if (usage.input || usage.output) errorCode = 'PROVIDER_FAILED';
      else errorCode = sent ? 'UNKNOWN_OUTCOME' : error instanceof Failure ? error.code : 'DISPATCH_FAILED';
    }
    try {
      const result = await ctx.controlApi?.settleModelCall({
        ...request,
        callId,
        usage,
        message,
        errorCode,
        diagnostic,
      });
      if (object(result).feedback) ctx.correction?.(object(object(result).feedback));
      const rejected = object(result).errorCode;
      if (typeof rejected === 'string') {
        errorCode = rejected;
        message = undefined;
      }
    } catch {
      message = undefined;
      errorCode = 'UNKNOWN_OUTCOME';
    }
    ctx.emit?.('agent.usage', { usage, replay: false });
    finish(
      out,
      message ?? {
        role: 'assistant',
        api: placeholder.api,
        provider: 'verso',
        model: 'route',
        content: [],
        usage,
        timestamp: Date.now(),
        stopReason: signal.aborted ? 'aborted' : 'error',
        errorMessage: errorCode,
      },
    );
  }
  void run().catch(() =>
    finish(out, {
      role: 'assistant',
      api: placeholder.api,
      provider: 'verso',
      model: 'route',
      content: [],
      usage: emptyUsage,
      timestamp: Date.now(),
      stopReason: 'error',
      errorMessage: 'UNKNOWN_OUTCOME',
    }),
  );
  return out;
}

export async function probeTurn(
  req: { connection: Connection; context: Context; schema?: Data },
  signal: AbortSignal,
) {
  if (
    req.context?.messages?.some(
      (m) =>
        Array.isArray(m.content) && m.content.some((p) => !['image', 'text', 'toolCall'].includes(p.type)),
    )
  )
    throw new Failure('INVALID_PROBE');
  if (
    !req.connection ||
    !Array.isArray(req.context?.messages) ||
    req.context.messages.length > 3 ||
    req.context.tools?.some((t) => t.name !== 'probe_receipt')
  )
    throw new Failure('INVALID_PROBE');
  const stream = await dispatch(
    normalizeContext(req.context),
    signal,
    { callId: 'probe', connection: req.connection },
    {},
    { schema: req.schema, probe: true },
  );
  const message = await stream.result();
  if (message.stopReason === 'error' || message.stopReason === 'aborted')
    throw new Failure(message.errorMessage ?? 'PROVIDER_ERROR', 502);
  return {
    providerContext: object(message).providerContext,
    content: message.content,
    stopReason: message.stopReason,
    usage: message.usage,
  };
}
