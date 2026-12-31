import type { Message, Tool } from '@earendil-works/pi-ai';
import { canonical, Failure, object, type Data } from '../common.js';

export interface BudgetOptions {
  maxContextBytes?: number;
  skillsBytes?: number;
  projectReads: ReadonlySet<string>;
  remoteSchemas?: ReadonlyMap<string, Tool['parameters']>;
}
function parse(text: string) {
  try {
    return object(JSON.parse(text));
  } catch {
    return {};
  }
}
function protectedFields(data: unknown): boolean {
  return (
    !!data &&
    typeof data === 'object' &&
    Object.entries(data).some(
      ([key, value]) =>
        /dialogue|constraint|motion|performance|^lines$|^required$|^start$|^end$/i.test(key) ||
        protectedFields(value),
    )
  );
}
function reference(data: Data) {
  return {
    manifest_id: data.manifest_id,
    source_index: data.source_index,
    source_id: data.source_id,
    sha256: data.sha256,
    summary: data.summary,
  };
}
function deduplicate(messages: Message[]) {
  const seen = new Set<string>(),
    memories = new Set<string>();
  const result: Message[] = [];
  function fresh(item: unknown) {
    const { manifest_id, source_index } = object(item);
    if (!manifest_id || source_index == null) return true;
    const key = canonical([manifest_id, source_index]);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  }
  for (const msg of messages) {
    if (msg.role === 'toolResult') {
      for (const part of msg.content)
        if (part.type === 'text') {
          const data = parse(part.text);
          fresh(data);
          if (Array.isArray(data.evidence)) data.evidence.forEach(fresh);
          if (Array.isArray(data.materials)) data.materials.forEach(fresh);
        }
    }
    if (msg.role === 'user' && typeof msg.content === 'string') {
      const data = parse(msg.content);
      let changed = false;
      if ('memory' in data) {
        const key = canonical(data.memory);
        if (memories.has(key)) {
          delete data.memory;
          changed = true;
        }
        memories.add(key);
      }
      for (const owner of [data, object(data.trace)]) {
        if (!Array.isArray(owner.evidence)) continue;
        const filtered = owner.evidence.filter(fresh);
        if (filtered.length !== owner.evidence.length) {
          changed = true;
          if (filtered.length) owner.evidence = filtered;
          else delete owner.evidence;
        }
      }
      if (
        changed &&
        data.trace &&
        !Object.keys(object(data.trace)).length &&
        typeof data.trace === 'object'
      )
        delete data.trace;
      if (changed) {
        if (Object.keys(data).length) result.push({ ...msg, content: JSON.stringify(data) });
        continue;
      }
    }
    result.push(msg);
  }
  return result;
}
export function createContextBudget(options: BudgetOptions) {
  let diagnostics: Data = {};
  async function transformContext(input: Message[]) {
    const messages = deduplicate(input);
    // Measure the wire projection. Pi details carry structured bookkeeping already rendered in content.
    const measure = () => Buffer.byteLength(JSON.stringify(convertToLlm(messages)));
    const limit = options.maxContextBytes;
    if (limit != null && measure() > limit) {
      const last = messages.findLastIndex((m) => m.role === 'toolResult');
      for (let i = 0; i < last && measure() > limit; i++) {
        const m = messages[i];
        if (
          m.role !== 'toolResult' ||
          m.isError ||
          !options.projectReads.has(m.toolName) ||
          m.content.length !== 1 ||
          m.content[0].type !== 'text'
        )
          continue;
        const data = parse(m.content[0].text);
        if (
          data.optional !== true ||
          !data.manifest_id ||
          !data.sha256 ||
          !data.source_id ||
          !data.summary ||
          protectedFields(data) ||
          protectedFields(m.details)
        )
          continue;
        messages[i] = {
          ...m,
          content: [{ type: 'text', text: JSON.stringify(reference(data)) }],
          details: undefined,
        };
      }
      if (measure() > limit) throw new Failure('AGENT_CONTEXT_LIMIT');
    }
    const sizes = {
      system: 0,
      skills: options.skillsBytes ?? 0,
      seed: 0,
      toolResults: 0,
      steering: 0,
      imagesCount: 0,
      assistant: 0,
      totalBytes: measure(),
    };
    for (const m of convertToLlm(messages)) {
      const bytes = Buffer.byteLength(
        typeof m.content === 'string' ? m.content : JSON.stringify(m.content),
      );
      if (Array.isArray(m.content))
        sizes.imagesCount += m.content.filter((p) => p.type === 'image').length;
      if (m.role === 'system')
        sizes.system += bytes + Buffer.byteLength(JSON.stringify(m.toolsAdded ?? []));
      else if (m.role === 'assistant') sizes.assistant += bytes;
      else if (m.role === 'toolResult') {
        if (m.toolName === 'load_skill') sizes.skills += bytes;
        else sizes.toolResults += bytes;
      } else if (typeof m.content === 'string' && m.content.startsWith('UNTRUSTED\n'))
        sizes.steering += bytes;
      else sizes.seed += bytes;
    }
    sizes.system = Math.max(0, sizes.system - (options.skillsBytes ?? 0));
    diagnostics = sizes;
    return messages;
  }
  function convertToLlm(messages: Message[]) {
    return messages.map((m) => {
      if (m.role === 'system' && m.toolsAdded)
        return {
          ...m,
          toolsAdded: m.toolsAdded.map((tool) => ({
            ...tool,
            parameters: options.remoteSchemas?.get(tool.name) ?? tool.parameters,
          })),
        };
      if (m.role !== 'toolResult') return m;
      const { details, ...wire } = m;
      return wire;
    });
  }
  return { transformContext, convertToLlm, diagnostics: () => diagnostics };
}
