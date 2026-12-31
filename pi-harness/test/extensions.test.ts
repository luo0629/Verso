import { expect, test, vi } from 'vitest';
import { createContextBudget } from '../src/extensions/context-budget.js';
import { createAuthorityGuard, guardPatch } from '../src/extensions/authority-guard.js';
import { createDeterministicRepair, clean } from '../src/extensions/deterministic-repair.js';
import { createOrchestration, steer } from '../src/extensions/orchestration-hitl.js';
import { terminalTools } from '../src/tools/terminal-tools.js';
import { startLease } from '../src/runtime/lease.js';

const evidence = { manifest_id: 'm', source_index: 0, source_id: 's', sha256: 'abc', summary: 'summary' };
const user = (value: unknown) => ({ role: 'user' as const, content: JSON.stringify(value), timestamp: 0 });
const read = (extra: object = {}) => ({
  role: 'toolResult' as const,
  toolName: 'read',
  toolCallId: 'id',
  timestamp: 0,
  isError: false,
  content: [
    {
      type: 'text' as const,
      text: JSON.stringify({ ...evidence, optional: true, text: '中'.repeat(500), ...extra }),
    },
  ],
});
test('keeps the append-only prefix, accounts in bytes and removes repeated memory and evidence', async () => {
  const budget = createContextBudget({ projectReads: new Set(['read']) });
  const prefix = [user({ memory: 'remember' }), read()];
  const messages = await budget.transformContext([
    ...prefix,
    user({
      memory: 'remember',
      evidence: [evidence],
      trace: { evidence: [evidence] },
      instruction: '继续',
    }),
  ]);
  expect(messages.slice(0, 2)).toEqual(prefix);
  expect(messages[2]).toEqual(user({ instruction: '继续' }));
  expect(budget.diagnostics().toolResults).toBeGreaterThan(1500);
  expect(JSON.stringify(budget.diagnostics())).not.toContain('remember');
});
test('only explicitly optional earlier payloads can fold, never required fields', async () => {
  const budget = createContextBudget({ maxContextBytes: 2500, projectReads: new Set(['read']) });
  const original = read();
  const messages = await budget.transformContext([original, read()]);
  const first = messages[0];
  if (first.role !== 'toolResult' || first.content[0].type !== 'text') throw new Error('missing reference');
  expect(JSON.parse(first.content[0].text)).toEqual(evidence);
  expect(messages[1]).toEqual(original);
  for (const fields of [
    { motion: { start: 'here', end: 'there' } },
    { dialogue_line_ids: ['a'] },
    { constraints: 'must' },
    { optional: false },
  ])
    await expect(budget.transformContext([read(fields), read()])).rejects.toThrow('AGENT_CONTEXT_LIMIT');
});
test('fences aborted tools, remembers only successful reads of the same version', async () => {
  let active = true;
  const guard = createAuthorityGuard({
    active: () => active,
    stopped: () => false,
    deduplicateReads: new Set(['read']),
    scenes: [],
    repairs: () => [],
  });
  const ctx: any = { args: { id: 1 }, toolCall: { name: 'read', id: 'prior' } };
  ctx.result = { details: { version_sha256: 'a'.repeat(64) } };
  guard.remember({ ...ctx, isError: true });
  expect(await guard.beforeToolCall(ctx)).toBeUndefined();
  guard.remember(ctx);
  expect((await guard.beforeToolCall(ctx))?.reason).toContain('prior');
  const other = { ...ctx, args: { id: 2 }, result: { details: { version_sha256: 'b'.repeat(64) } } };
  guard.remember(other);
  expect((await guard.beforeToolCall(ctx))?.reason).toContain('prior');
  guard.remember({ ...ctx, result: { details: { status: 'PENDING_EXTERNAL' } } });
  expect((await guard.beforeToolCall(other))?.block).toBe(true);
  guard.remember({ ...ctx, result: { details: {} } });
  expect(await guard.beforeToolCall(ctx)).toBeUndefined();
  expect((await guard.beforeToolCall(ctx, AbortSignal.abort()))?.block).toBe(true);
  active = false;
  expect((await guard.beforeToolCall(ctx))?.terminate).toBe(true);
});
test('failed heartbeats fence the lease', async () => {
  vi.useFakeTimers();
  const controller = new AbortController();
  const lease = startLease(3, async () => ({ valid: false }), controller);
  try {
    await vi.advanceTimersByTimeAsync(1001);
    expect(lease.active()).toBe(false);
    expect(controller.signal.aborted).toBe(true);
  } finally {
    lease.close();
    vi.useRealTimers();
  }
});
const shot = {
  scene_id: 'scene',
  dialogue_line_ids: ['1'],
  asset_version_id: 'a',
  continuity_mode: 'continuous',
  motion: { start: 'a', action: 'move', end: 'b' },
  duration_ms: 800,
  visual_description: 'v',
};
const repairs = [
  {
    scene_id: 'scene',
    slot: 0,
    allowed_fields: ['motion.start', 'continuity_mode', 'asset_version_id'],
    linked_fields: ['motion.end', 'motion.action', 'visual_description'],
  },
];
const scenes = [{ scene_id: 'scene', shots: [shot, shot] }];
test('targets slots, permits linked fields, protects identity, untouched lines, assets and continuity', () => {
  const check = (edit: object) =>
    guardPatch({ scene_id: 'scene', start: 0, end: 1, shots: [{ ...shot, ...edit }] }, scenes, repairs);
  for (const edit of [
    { scene_id: 'new' },
    { dialogue_line_ids: ['2'] },
    { asset_version_id: 'other' },
    { continuity_mode: 'independent' },
  ])
    expect(check(edit)).toContain('IMMUTABLE');
  expect(check({})).toBe('DIRECTOR_PATCH_EMPTY');
  expect(
    guardPatch(
      { scene_id: 'scene', start: 1, end: 2, shots: [{ ...shot, dialogue_line_ids: ['2'] }] },
      scenes,
      [{ scene_id: 'scene', slot: 0, allowed_fields: ['dialogue_line_ids'], linked_slots: [1] }],
    ),
  ).toBeUndefined();
  expect(check({ duration_ms: 900 })).toContain('DENIED');
  expect(
    check({ motion: { start: 'b', action: 'stay', end: 'c' }, visual_description: 'still' }),
  ).toBeUndefined();
  expect(
    guardPatch({ scene_id: 'scene', start: 1, end: 2, shots: [{ ...shot, duration_ms: 900 }] }, scenes, [
      { ...repairs[0], code: 'DIRECTOR_SCENE_DURATION', linked_slots: [1], linked_fields: ['duration_ms'] },
    ]),
  ).toBeUndefined();
});
test('only restore the checked shot to its enclosing scene', () => {
  const corrupt = [{ scene_id: 'scene', shots: [{ ...shot, scene_id: 'wrong' }] }];
  const patch = { scene_id: 'scene', start: 0, end: 1, shots: [{ ...shot, scene_id: 'scene' }] };
  const grant = { scene_id: 'scene', slot: 0, code: 'DIRECTOR_SHOT_SCENE', allowed_fields: ['scene_id'] };
  expect(guardPatch(patch, corrupt, [grant])).toBeUndefined();
  expect(guardPatch(patch, corrupt, [])).toContain('IMMUTABLE');
  expect(guardPatch(patch, corrupt, [{ ...grant, slot: 1 }])).toContain('IMMUTABLE');
  expect(guardPatch({ ...patch, shots: [{ ...shot, scene_id: 'foreign' }] }, corrupt, [grant])).toContain(
    'IMMUTABLE',
  );
});
test('structural changes require local grants and preserve frozen shot identity and motion', () => {
  const base = { ...shot, shot_no: 1, continuity_mode: 'independent', dialogue_line_ids: [] };
  const grant = { scene_id: 'scene', slot: 0, allowed_fields: ['duration_ms', 'dialogue_line_ids'] };
  const next = { ...base, shot_no: 2 };
  const insert = { scene_id: 'scene', start: 0, end: 0, shots: [{ ...base, dialogue_line_ids: ['1'] }] };
  const scene = { scene_id: 'scene', shots: [base, next] };
  expect(guardPatch(insert, [scene], [grant])).toBeUndefined();
  expect(guardPatch(insert, [scene], [])).toContain('SCOPE');
  expect(guardPatch(insert, [scene], [{ ...grant, slot: 1 }])).toContain('SCOPE');
  for (const edit of [
    { scene_id: 'foreign' },
    { asset_version_id: 'foreign' },
    { motion: { ...base.motion, start: 'different' } },
    { speaker_id: 'foreign' },
  ]) {
    const patch = { ...insert, shots: [{ ...insert.shots[0], ...edit }] };
    expect(guardPatch(patch, [scene], [grant])).toContain('SCOPE');
  }
  for (const edit of [
    { continuity_mode: 'continuous' },
    { motion: { ...base.motion, continuity_mode: 'continuous' } },
    { performance: { continuity_mode: 'continuous' } },
    { scene_id: 'foreign' },
  ]) {
    const changed = { ...base, ...edit };
    expect(guardPatch({ ...insert, shots: [changed] }, [{ ...scene, shots: [changed] }], [grant])).toContain(
      'SCOPE',
    );
  }
  const deletion = { ...insert, end: 1, shots: [] };
  expect(guardPatch(deletion, [scene], [grant])).toBeUndefined();
  expect(guardPatch(deletion, [{ ...scene, shots: [base] }], [grant])).toContain('SCOPE');
  expect(
    guardPatch(deletion, [{ ...scene, shots: [base, { ...next, asset_version_id: 'other' }] }], [grant]),
  ).toContain('SCOPE');
  const half = { ...base, duration_ms: 400 };
  const split = { ...insert, end: 1, shots: [half, { ...half, dialogue_line_ids: ['1'] }] };
  expect(guardPatch(split, [scene], [grant])).toBeUndefined();
  expect(guardPatch({ ...split, shots: [half, base] }, [scene], [grant])).toContain('SCOPE');
});
const receipt = {
  accepted: true,
  valid: true,
  issue_count: 0,
  issues: [],
  issues_truncated: false,
  check_sha256: 'check',
  content_sha256: 's',
};
const invalid = {
  ...receipt,
  issue_count: 1,
  valid: false,
  issues: [{ code: 'MOTION', scene_id: 'scene', slot: 0, repair: repairs[0] }],
};
function check(details: object, patch?: object, id = 'a', source = 's'): any {
  return {
    toolCall: { name: 'check_director_storyboard', id },
    args: { source_sha256: source, patch },
    result: { details },
  };
}
test('truncated receipts fail closed, REVISE must precede an unpatched merged ACCEPT', async () => {
  const repair = createDeterministicRepair({});
  const validate = (decision: string, source_sha256 = 's') =>
    repair.validate('submit_revision_decision', { decision, source_sha256, check_sha256: 'check' });
  expect(repair.validate('check_director_storyboard', { patch: {} })).toBe('DIRECTOR_PATCH_EMPTY');
  const truncated = { ...receipt, issues_truncated: true };
  expect(clean(truncated)).toBe(false);
  expect((await repair.afterToolCall(check(truncated)))?.isError).toBe(true);
  expect(validate('ACCEPT')).toBeTruthy();
  await repair.afterToolCall(check(invalid));
  expect(repair.repairs()[0].slot).toBe(0);
  const merged = { ...receipt, content_sha256: 'new' };
  await repair.afterToolCall(check(merged, { scene_id: 'scene' }));
  expect(validate('ACCEPT')).toBe('REVISE_THEN_RECHECK');
  expect(validate('REVISE')).toBeUndefined();
  await repair.afterToolCall(check(merged, undefined, 'b', 'new'));
  expect(validate('REVISE', 'new')).toBeTruthy();
  expect(validate('ACCEPT', 'new')).toBeUndefined();
});
test('screenwriter patch validation stays independent from director repair', async () => {
  const guard = createAuthorityGuard({
    active: () => true,
    stopped: () => false,
    deduplicateReads: new Set(),
    scenes: [],
    repairs: () => [],
  });
  expect(
    await guard.beforeToolCall({
      args: { patch: { scenes: [] } },
      toolCall: { name: 'check_screenwriter_patch' },
    } as any),
  ).toBeUndefined();
});
test('persists the no-progress circuit across restart and enforces round exhaustion', async () => {
  const actions: any[] = [];
  const first = createDeterministicRepair({
    persist: async (progress) => {
      actions.push({ progress });
    },
  });
  await first.afterToolCall(check(invalid));
  await first.afterToolCall(check(invalid, { scene_id: 'scene' }, '1'));
  expect(first.failure).toBeUndefined();
  const second = createDeterministicRepair({ actions, state: first.state });
  await second.afterToolCall(check(invalid, { scene_id: 'scene' }, '2'));
  expect(second.failure).toBe('DIRECTOR_REPAIR_NO_PROGRESS');
  expect(second.finishTurn()).toEqual({ action: 'end' });
  const exhausted = createDeterministicRepair({ state: { remaining: 0 } });
  expect(exhausted.validate('check_director_storyboard', { patch: { start: 1 } })).toBe(
    'DIRECTOR_REPAIR_NO_PROGRESS',
  );
});
test.each(['producer', 'director'])(
  'isolated delegation, human and media waits, untrusted steering for %s',
  async (agent) => {
    const store: any = {
      recordQuestion: vi.fn(),
      submitDelivery: vi.fn().mockResolvedValue({ accepted: true }),
    };
    const outcome: any = {};
    const spawn = vi.fn().mockResolvedValue({ status: 'COMPLETED' });
    const opts = {
      agent,
      store,
      outcome,
      spawn,
      emit: vi.fn(),
      runId: 'r',
      rootRunId: 'root',
      stepKey: 'step',
      delegates: ['art_director'],
    };
    const ext = createOrchestration(opts);
    await ext.tools[0].execute('call', { agent: 'art_director', task: 'compare' });
    expect(spawn).toHaveBeenCalledWith(
      expect.objectContaining({ parentRunId: 'r', rootRunId: 'root', agent: 'art_director' }),
    );
    const [delivery, human] = terminalTools({
      ...opts,
      human: ext.human,
      name: 'submit_result',
      schema: { type: 'object' },
    });
    await human.execute('h', { question: 'clarify' });
    expect(store.recordQuestion).toHaveBeenCalledOnce();
    expect(outcome.value.status).toBe('HUMAN_REVIEW');
    await delivery.execute('esc', { decision: 'ESCALATE', reason: 'reason' });
    expect(store.recordQuestion).toHaveBeenCalledTimes(2);
    const [revision] = terminalTools({
      ...opts,
      human: ext.human,
      name: 'submit_revision_decision',
      schema: { type: 'object' },
    });
    const escalation = { decision: 'ESCALATE', reason: 'reason' };
    await revision.execute('director', escalation);
    expect(outcome.value).toEqual({ status: 'COMPLETED', result: escalation });
    const [critique] = terminalTools({
      ...opts,
      human: ext.human,
      name: 'submit_scene_rewrite',
      schema: { type: 'object' },
    });
    const report = { decision: 'ESCALATE', issues: [{ problem: 'clarify' }] };
    await critique.execute('writer', report);
    expect(outcome.value).toEqual({ status: 'COMPLETED', result: report });
    expect(store.recordQuestion).toHaveBeenCalledTimes(2);
    outcome.value = undefined;
    expect(ext.afterToolCall(check({ status: 'PENDING_EXTERNAL' }))).toEqual({ terminate: true });
    expect(outcome.value.status).toBe('WAITING_EXTERNAL');
    const live = { steer: vi.fn() };
    steer(live, 'new input', opts.emit);
    expect(live.steer.mock.calls[0][0].content).toMatch(/^UNTRUSTED/);
  },
);
