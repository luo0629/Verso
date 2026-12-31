import type { AgentTool } from '@earendil-works/pi-agent-core';
import type { ImageContent, TextContent } from '@earendil-works/pi-ai';
import { actionKey, Failure, type Data } from '../common.js';
import type { SessionStore } from '../runtime/session-store.js';

export interface DomainDeclaration {
  name: string;
  kind: 'project_read' | 'domain_action';
  description: string;
  inputSchema: Data;
  outputSchema?: Data;
  deduplicateReads: boolean;
}
export interface Catalog {
  tools: DomainDeclaration[];
  catalogSha256: string;
}
export interface Invocation {
  name: string;
  callId: string;
  idempotency_key: string;
  arguments: Data;
}
interface Result {
  content: (TextContent | ImageContent)[];
  details: Data;
  isError: boolean;
}
export interface DomainRun {
  store: Pick<SessionStore, 'toolCatalog' | 'invokeTool'>;
  stepKey: string;
  signal: AbortSignal;
  abort: (failure: Failure) => void;
}

export function validName(value: unknown): value is string {
  return typeof value === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(value);
}

export function checkDomainName(name: string, seen: ReadonlySet<string>) {
  if (
    name.startsWith('submit_') ||
    ['request_human_decision', 'load_skill', 'delegate_agent', 'consult_art_director'].includes(name)
  )
    throw new Failure('RESERVED_TOOL');
  if (seen.has(name)) throw new Failure('DUPLICATE_TOOL');
}

function record(value: unknown): value is Data {
  return !!value && typeof value === 'object' && !Array.isArray(value);
}

function exact(value: Data, keys: string[]) {
  return Object.keys(value).length === keys.length && keys.every((k) => Object.hasOwn(value, k));
}

export function assertCatalog(value: unknown): asserts value is Catalog {
  const invalid = new Failure('INVALID_TOOL_CATALOG', 502);
  if (
    !record(value) ||
    !exact(value, ['tools', 'catalogSha256']) ||
    typeof value.catalogSha256 !== 'string' ||
    !/^[a-f0-9]{64}$/.test(value.catalogSha256) ||
    !Array.isArray(value.tools) ||
    value.tools.length > 64
  )
    throw invalid;
  const seen = new Set<string>();
  let last = '';
  for (const tool of value.tools) {
    if (!record(tool) || !validName(tool.name)) throw invalid;
    checkDomainName(tool.name, seen);
    const read = tool.kind === 'project_read';
    if (
      tool.name <= last ||
      (!read && tool.kind !== 'domain_action') ||
      !exact(tool, [
        'name',
        'kind',
        'description',
        'inputSchema',
        'deduplicateReads',
        ...(read ? ['outputSchema'] : []),
      ]) ||
      typeof tool.description !== 'string' ||
      !tool.description.trim() ||
      typeof tool.deduplicateReads !== 'boolean' ||
      (!read && tool.deduplicateReads) ||
      !record(tool.inputSchema) ||
      tool.inputSchema.type !== 'object' ||
      (read && (!record(tool.outputSchema) || tool.outputSchema.type !== 'object'))
    )
      throw invalid;
    seen.add(tool.name);
    last = tool.name;
  }
}

export function assertResult(value: unknown): asserts value is Result {
  const invalid = new Failure('TOOL_OUTCOME_UNKNOWN', 502);
  if (
    !record(value) ||
    !exact(value, ['content', 'details', 'isError']) ||
    typeof value.isError !== 'boolean' ||
    !record(value.details) ||
    !Array.isArray(value.content) ||
    !value.content.length
  )
    throw invalid;
  const [text, ...images] = value.content;
  if (
    !record(text) ||
    !exact(text, ['type', 'text']) ||
    text.type !== 'text' ||
    typeof text.text !== 'string'
  )
    throw invalid;
  try {
    if (!record(JSON.parse(text.text))) throw invalid;
  } catch {
    throw invalid;
  }
  const pending = value.details.status === 'PENDING_EXTERNAL';
  const waiting = value.details.waiting_for;
  if (
    (value.isError && typeof value.details.code !== 'string') ||
    (pending &&
      (value.isError ||
        !record(waiting) ||
        !exact(waiting, ['run_id', 'tool_name', 'idempotency_key', 'arguments']) ||
        typeof waiting.run_id !== 'string' ||
        !validName(waiting.tool_name) ||
        typeof waiting.idempotency_key !== 'string' ||
        !/^loop-[0-9a-f]{64}$/.test(waiting.idempotency_key) ||
        !record(waiting.arguments))) ||
    ('completion' in value.details && (pending || value.isError || !record(value.details.completion))) ||
    (images.length && (pending || value.isError || !Array.isArray(value.details.evidence)))
  )
    throw invalid;
  for (const image of images) {
    if (
      !record(image) ||
      !exact(image, ['type', 'data', 'mimeType']) ||
      image.type !== 'image' ||
      typeof image.mimeType !== 'string' ||
      !/^image\/(png|jpeg|webp|gif)$/.test(image.mimeType) ||
      typeof image.data !== 'string' ||
      !image.data ||
      Buffer.from(image.data, 'base64').toString('base64') !== image.data
    )
      throw invalid;
  }
}

// Pi catches tool exceptions. Abort the owning run before Pi can feed one back to the model.
async function controlled<T>(run: DomainRun, operation: () => Promise<T>, fallback: string) {
  try {
    run.signal.throwIfAborted();
    const result = await operation();
    run.signal.throwIfAborted();
    return result;
  } catch (error) {
    if (run.signal.aborted) throw run.signal.reason;
    const failure = error instanceof Failure ? error : new Failure(fallback, 502);
    run.abort(failure);
    throw failure;
  }
}

export function discover(run: DomainRun) {
  return controlled(run, () => run.store.toolCatalog(run.signal), 'CONTROL_UNAVAILABLE');
}

export function domainTool(tool: DomainDeclaration, run: DomainRun): AgentTool<any> {
  const { name, description, inputSchema } = tool;
  return {
    name,
    label: name,
    description,
    parameters: inputSchema,
    execute(callId, args, signal) {
      return controlled(
        run,
        () =>
          run.store.invokeTool(
            {
              name,
              callId,
              arguments: args,
              idempotency_key: actionKey(run.stepKey, callId),
            },
            signal ? AbortSignal.any([run.signal, signal]) : run.signal,
          ),
        'TOOL_OUTCOME_UNKNOWN',
      );
    },
  };
}
