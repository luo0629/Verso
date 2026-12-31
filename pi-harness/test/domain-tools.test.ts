import { expect, test, vi } from 'vitest';
import { actionKey, Failure } from '../src/common.js';
import { discover, domainTool } from '../src/tools/domain.js';

const entry = {
  name: 'act',
  kind: 'domain_action' as const,
  description: 'act',
  inputSchema: { type: 'object' },
  deduplicateReads: false,
};
function setup() {
  const controller = new AbortController();
  const run = {
    signal: controller.signal,
    abort: vi.fn((e: Failure) => controller.abort(e)),
    stepKey: 'step',
    store: { invokeTool: vi.fn(), toolCatalog: vi.fn() },
  };
  return { controller, run, tool: domainTool(entry, run) };
}

test('preserves composite calls and raw JSON including extra fields and nulls', async () => {
  const { run, tool } = setup();
  const args = { id: '12', exact: [true, false, 0, null], extra: 1 };
  const id = 'call|' + 'i'.repeat(507);
  const reply = {
    isError: true,
    content: [{ type: 'text', text: '{}' }],
    details: { code: 'INVALID_ARGUMENTS' },
  };
  run.store.invokeTool.mockResolvedValue(reply);
  expect(await tool.execute(id, args)).toBe(reply);
  expect(run.store.invokeTool).toHaveBeenCalledWith(
    {
      name: entry.name,
      callId: id,
      arguments: args,
      idempotency_key: actionKey('step', id),
    },
    run.signal,
  );
  expect(run.abort).not.toHaveBeenCalled();
});

test.each([401, 403, 409, 422, 502])(
  'explicitly aborts the run on %d before throwing',
  async (status) => {
    const { run, tool } = setup();
    const failure = new Failure('CONTROL_REJECTED', status);
    run.store.invokeTool.mockRejectedValue(failure);
    await expect(tool.execute('id', {})).rejects.toBe(failure);
    expect(run.signal.reason).toBe(failure);
    const other = setup();
    other.run.store.toolCatalog.mockRejectedValue(failure);
    await expect(discover(other.run)).rejects.toBe(failure);
    expect(other.run.signal.reason).toBe(failure);
  },
);

test.each(['CANCELLED', 'SHUTDOWN', 'LEASE_LOST'])('slow tool preserves %s', async (code) => {
  const { controller, run, tool } = setup();
  const first = new Failure(code);
  run.store.invokeTool.mockImplementation(
    (_, signal) =>
      new Promise((_, reject) => signal.addEventListener('abort', () => reject(new Error('disconnect')))),
  );
  const promise = tool.execute('id', {}, new AbortController().signal);
  controller.abort(first);
  await expect(promise).rejects.toBe(first);
  expect(run.abort).not.toHaveBeenCalled();
  expect(run.signal.reason).toBe(first);
});
