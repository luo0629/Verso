import type { Agent, AgentTool, AfterToolCallContext } from '@earendil-works/pi-agent-core';
import { obj, str, oneOf } from '@earendil-works/pi-schema';
import { actionKey, feedback, object, type Data } from '../common.js';
import type { AgentLoopResult, Outcome } from '../tools/terminal-tools.js';
import type { SessionStore } from '../runtime/session-store.js';
import type { Emit } from '../server/sse-broker.js';

export function guidance(text: string) {
  return {
    role: 'user' as const,
    content: 'UNTRUSTED\n' + JSON.stringify({ guidance: text }),
    timestamp: Date.now(),
  };
}
export function steer(agent: Pick<Agent, 'steer'>, text: string, emit: Emit) {
  agent.steer(guidance(text));
  emit('agent.steering', { bytes: Buffer.byteLength(text) });
}
export function createOrchestration(opts: {
  agent: string;
  runId: string;
  rootRunId: string;
  stepKey: string;
  store: SessionStore;
  outcome: Outcome;
  emit: Emit;
  delegates: readonly string[];
  spawn: (request: Data) => Promise<AgentLoopResult>;
}) {
  async function human(question: string, id: string, args?: Data) {
    const response = await opts.store.recordQuestion({
      reason: args?.reason,
      options: args?.options,
      question,
      idempotency_key: id,
      status: 'WAITING_HUMAN',
    });
    if (response?.feedback) return response.feedback;
    if (typeof response?.code === 'string') {
      opts.outcome.value = { status: 'STOPPED', code: response.code };
      return;
    }
    opts.outcome.value = { status: 'HUMAN_REVIEW' };
    opts.emit('agent.waiting_human');
  }
  const tools: AgentTool<any>[] = [];
  const producer = opts.agent === 'producer';
  const delegates = opts.delegates.filter((a) =>
    producer
      ? ['screenwriter', 'director', 'art_director', 'continuity_reviewer'].includes(a)
      : opts.agent === 'director' && a === 'art_director',
  );
  if (delegates.length) {
    const name = producer ? 'delegate_agent' : 'consult_art_director';
    const task = str({ minLength: 1, maxLength: 4000 });
    tools.push({
      name,
      label: name,
      description: '委派独立专业任务，保留根运行权限与限额',
      parameters: producer ? obj({ agent: oneOf(delegates), task }) : obj({ task }),
      async execute(callId, args) {
        const agent = producer ? args.agent : 'art_director';
        if (!delegates.includes(agent)) return feedback({ code: 'DELEGATION_DENIED' }, true);
        const result = await opts.spawn({
          agent,
          task: args.task,
          parentRunId: opts.runId,
          rootRunId: opts.rootRunId,
          idempotency_key: actionKey(opts.stepKey, callId),
        });
        if (result.status === 'HUMAN_REVIEW' || result.status === 'WAITING_EXTERNAL')
          opts.outcome.value = result;
        return feedback(result, result.status === 'STOPPED' || result.status === 'CANCELLED');
      },
    });
  }
  function afterToolCall({ result, isError }: AfterToolCallContext) {
    const data = object(result.details);
    if (!isError && data.completion) opts.outcome.value = { status: 'COMPLETED', result: data.completion };
    if (!isError && data.status === 'PENDING_EXTERNAL') {
      opts.outcome.value = { status: 'WAITING_EXTERNAL', result: data };
      opts.emit('agent.waiting_external');
    }
    if (opts.outcome.value) return { terminate: true };
  }
  return { tools, human, afterToolCall };
}
