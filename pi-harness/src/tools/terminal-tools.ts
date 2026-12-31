import type { AgentTool } from '@earendil-works/pi-agent-core';
import { arr, compile, int, nullable, obj, oneOf, opt, str } from '@earendil-works/pi-schema';
import { actionKey, Failure, feedback, type Data } from '../common.js';
import type { SessionStore } from '../runtime/session-store.js';

const text = str({ minLength: 1 });
const hash = str({ pattern: '^[0-9a-f]{64}$' });
const item = obj({}, { open: true });
const items = arr(item, { minItems: 1 });
const open = { open: true };
const art = obj({
  draft: obj({ proposal: item, assessments: items, evidence: items }, open),
  comparison_sha256: hash,
});
const finding = obj({
  status: oneOf(['CLEAR', 'ISSUE', 'INSUFFICIENT']),
  time_ms: int({ minimum: 0 }),
  description: text,
});
export const terminalSchemas = {
  submit_producer_plan: obj({ goal_sha256: hash, summary: text, tasks: items, evidence: items }, open),
  submit_outline: obj(
    {
      schema_version: text,
      target_episode_count: int({ minimum: 1 }),
      episode_duration_ms: int({ minimum: 2500 }),
      episodes: items,
    },
    open,
  ),
  submit_script: obj(
    { title: text, summary: text, characters: arr(text, { minItems: 1 }), scenes: items },
    open,
  ),
  submit_scene_rewrite: obj(
    { estimated_duration_ms: int({ minimum: 1 }), scenes: arr(item), text: nullable(str()) },
    open,
  ),
  submit_director_plan: obj(
    {
      objective: text,
      script_version_id: text,
      script_sha256: hash,
      target_duration_ms: int(),
      estimated_duration_ms: int(),
      scenes: items,
      evidence: items,
      open_questions: arr(item),
    },
    open,
  ),
  submit_scene_draft: obj({ shots: items, evidence_indices: arr(int({ minimum: 1 }), { minItems: 3 }) }),
  submit_revision_decision: obj({
    schema_version: text,
    source_sha256: hash,
    check_sha256: hash,
    decision: oneOf(['ACCEPT', 'REVISE', 'ESCALATE']),
    reason: text,
    opinion_decision: opt(item),
  }),
  submit_art_proposal: art,
  submit_art_opinion: art,
  submit_continuity_report: obj({ summary: text, evidence: items, issues: arr(item) }, open),
  submit_temporal_report: obj({
    summary: text,
    observations: arr(obj({ time_ms: int({ minimum: 0 }), observation: text }), {
      minItems: 2,
      maxItems: 8,
    }),
    identity_and_costume: finding,
    flicker_and_distortion: finding,
    action_completion: finding,
    character_interaction: finding,
    spatial_and_prop_continuity: finding,
    unexplained_stillness: finding,
  }),
  request_human_decision: obj({ question: text }, open),
  submit_result: item,
};
export type TerminalName = keyof typeof terminalSchemas;
export interface AgentLoopResult {
  status: 'COMPLETED' | 'HUMAN_REVIEW' | 'WAITING_EXTERNAL' | 'STOPPED' | 'CANCELLED';
  result?: unknown;
  code?: string;
}
export interface Outcome {
  value?: AgentLoopResult;
}

export function terminalTools(opts: {
  name: TerminalName;
  schema?: Data;
  store: SessionStore;
  stepKey: string;
  outcome: Outcome;
  human: (question: string, id: string, args?: Data) => Promise<unknown>;
}): AgentTool<any>[] {
  if (opts.name === 'submit_result' && !opts.schema) throw new Failure('SCHEMA_REQUIRED');
  return ([opts.name, 'request_human_decision'] as const).map((name) => {
    const parameters = name === opts.name ? (opts.schema ?? terminalSchemas[name]) : terminalSchemas[name];
    const validator = compile(parameters);
    return {
      name,
      label: name,
      description:
        name === 'request_human_decision'
          ? '提交明确的人工决策问题并暂停'
          : '提交本阶段结构化结果，按字段反馈修正后重交',
      parameters,
      async execute(callId: string, args: Data) {
        if ((!opts.schema || name === 'request_human_decision') && !validator.check(args))
          return feedback({ errors: validator.errors(args) }, true);
        const id = actionKey(opts.stepKey, callId);
        if (name === 'request_human_decision') {
          const correction = await opts.human(String(args.question), id, args);
          if (correction) return feedback(correction, true);
          return feedback({ status: 'WAITING_HUMAN' });
        }
        const response = await opts.store.submitDelivery({ name, args, idempotency_key: id });
        if (response.accepted !== true) {
          if (response.recoverable !== true)
            opts.outcome.value = { status: 'STOPPED', code: response.code ?? 'DELIVERY_REJECTED' };
          return feedback(
            response.feedback ?? { code: response.code ?? 'DELIVERY_REJECTED', errors: response.errors },
            true,
          );
        }
        // Revision decisions are delivered to Python, which freezes the next question.
        if (name === 'submit_result' && args.decision === 'ESCALATE')
          await opts.human(String(args.reason), id + ':question');
        else opts.outcome.value = { status: 'COMPLETED', result: response.result ?? args };
        return feedback({ accepted: true });
      },
    };
  });
}
