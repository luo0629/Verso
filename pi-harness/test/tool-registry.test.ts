import { expect, test, vi } from 'vitest';
import { normalizeContext } from '@earendil-works/pi-ai';
import { ToolRegistry } from '../src/tools/registry.js';
import type { DomainDeclaration } from '../src/tools/domain.js';
import { createContextBudget } from '../src/extensions/context-budget.js';
import { contextHash } from '../src/providers/pi-ai-adapter.js';

const run = {
  store: { toolCatalog: vi.fn(), invokeTool: vi.fn() },
  stepKey: 'k',
  signal: new AbortController().signal,
  abort: vi.fn(),
};
const schema = { type: 'object', properties: { id: { type: 'integer', description: 'x'.repeat(2000) } } };
const local = {
  name: 'submit_result',
  label: 'result',
  description: 'submit',
  parameters: schema,
  execute: vi.fn(),
};
function declaration(name: string, read = false, deduplicateReads = false): DomainDeclaration {
  return {
    name,
    kind: read ? 'project_read' : 'domain_action',
    description: name,
    inputSchema: schema,
    ...(read ? { outputSchema: { type: 'object' } } : {}),
    deduplicateReads,
  };
}
function registry(
  tools: DomainDeclaration[],
  domainTools = tools.map((t) => t.name),
  reads = domainTools,
) {
  return new ToolRegistry({
    run,
    catalog: { tools, catalogSha256: '0'.repeat(64) },
    domainTools,
    reads,
    local: [local],
    delivery: local.name,
  });
}

test('intersects both allowlists and consumes classification independently of spelling', () => {
  const tools = [
    declaration('check_director_storyboard'),
    declaration('hidden', true),
    declaration('read', true, true),
    declaration('unlisted'),
    declaration('verso_action'),
  ];
  const r = registry(tools, ['check_director_storyboard', 'hidden', 'read', 'verso_action'], ['read']);
  expect([...r.sourceByName]).toEqual([
    ['check_director_storyboard', 'backend'],
    ['read', 'backend'],
    ['verso_action', 'backend'],
    ['submit_result', 'local'],
  ]);
  expect([...r.projectReads]).toEqual(['read']);
  expect([...r.deduplicateReads]).toEqual(['read']);
  expect(r.kind.get('verso_action')).toBe('domain_action');
  expect(registry(tools, []).tools).toEqual([local]);
});

test('rejects all collisions before filtering', () => {
  for (const name of [
    'submit_other',
    'request_human_decision',
    'load_skill',
    'delegate_agent',
    'consult_art_director',
  ])
    expect(() => registry([declaration(name)], [])).toThrow('RESERVED_TOOL');
  expect(() => registry([declaration('a'), declaration('a')], [])).toThrow('DUPLICATE_TOOL');
});

test('all seven reads fold, only the two immutable reads deduplicate', () => {
  const names = [
    'verso_read_content',
    'verso_read_shot_context',
    'verso_query_story_facts',
    'verso_read_visual_references',
    'verso_read_production_status',
    'verso_read_review_evidence',
    'verso_preview_change_impact',
  ];
  const tools = names
    .map((n, i) => declaration(n, true, i < 2))
    .sort((a, b) => a.name.localeCompare(b.name));
  const r = registry([declaration('check_director_storyboard'), ...tools]);
  expect(r.projectReads).toEqual(new Set(names));
  expect(r.deduplicateReads).toEqual(new Set(names.slice(0, 2)));
});

test('only execution sees open objects, budget and request identity use real schemas', async () => {
  const r = registry([declaration('domain')]);
  const messages: any[] = [{ role: 'system', content: 's', timestamp: 0, toolsAdded: r.executionTools }];
  expect(
    r.executionTools.every((t) => !t.parameters.properties && t.parameters.additionalProperties),
  ).toBe(true);
  const budget = createContextBudget(r);
  const wire = budget.convertToLlm(await budget.transformContext(messages));
  const expected = [{ ...messages[0], toolsAdded: r.tools }];
  expect(wire).toEqual(expected);
  expect(contextHash(normalizeContext({ messages: wire }))).toBe(
    contextHash(normalizeContext({ messages: expected })),
  );
  expect(contextHash(normalizeContext({ messages: wire }))).not.toBe(
    contextHash(normalizeContext({ messages })),
  );
  const bytes = Buffer.byteLength(JSON.stringify(wire));
  expect(budget.diagnostics().totalBytes).toBe(bytes);
  await expect(
    createContextBudget({ ...r, maxContextBytes: bytes - 1 }).transformContext(messages),
  ).rejects.toThrow('AGENT_CONTEXT_LIMIT');
});
