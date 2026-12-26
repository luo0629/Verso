import type { AfterToolCallContext } from '@earendil-works/pi-agent-core';
import { canonical, feedback, object, sha256, type Data } from '../common.js';
import type { Repair } from './authority-guard.js';

export interface Issue {
  code: string;
  scene_id: string;
  slot: number;
  field?: string;
  repair?: Repair;
}
export interface Receipt {
  accepted: boolean;
  valid: boolean;
  issue_count: number;
  issues_truncated: boolean;
  issues: Issue[];
  check_sha256: string;
  content_sha256: string | null;
}
interface Checked {
  source: string;
  patched: boolean;
  receipt: Receipt;
}
export interface RepairState {
  last?: Checked;
  baseline?: Receipt;
  remaining?: number;
}
interface Progress {
  sourceSha256: string;
  code: string;
  location: string;
  diffHash: string;
  noProgress: boolean;
  id: string;
}

export function clean(r: Receipt) {
  return (
    r.accepted === true &&
    r.valid === true &&
    r.issues_truncated === false &&
    r.issue_count === 0 &&
    r.issues?.length === 0 &&
    !!r.check_sha256 &&
    !!r.content_sha256
  );
}
const location = (issue: Issue) => canonical([issue.scene_id, issue.slot, issue.field]);
export function createDeterministicRepair(opts: {
  source?: string;
  operation?: string;
  state?: RepairState;
  actions?: Data[];
  persist?: (progress: Progress) => Promise<void>;
}) {
  const state = opts.state ?? {};
  const history = (opts.actions ?? []).flatMap((a) => (a.progress ? [a.progress as Progress] : []));
  let failure: string | undefined;
  function consecutive() {
    const [a, b] = history.slice(-2);
    return a && b && a.noProgress && b.noProgress && a.code === b.code && a.location === b.location;
  }
  if (consecutive()) failure = 'DIRECTOR_REPAIR_NO_PROGRESS';
  function validate(name: string, args: Data) {
    if (name === 'check_director_storyboard') {
      if (
        (opts.source && args.source_sha256 !== opts.source) ||
        (opts.operation && args.operation_key !== opts.operation)
      )
        return 'DIRECTOR_SOURCE_MISMATCH';
      if (args.patch != null) {
        if (!Object.keys(object(args.patch)).length) return 'DIRECTOR_PATCH_EMPTY';
        if (state.remaining != null && state.remaining <= 0) return (failure = 'DIRECTOR_REPAIR_NO_PROGRESS');
        if (!state.baseline) return 'CHECK_UNPATCHED_FIRST';
      }
    }
    if (name !== 'submit_revision_decision') return;
    const last = state.last;
    if (
      !last ||
      !last.receipt.accepted ||
      !last.receipt.check_sha256 ||
      args.source_sha256 !== last.source ||
      args.check_sha256 !== last.receipt.check_sha256
    )
      return 'CHECK_RECEIPT_REQUIRED';
    if (last.patched) {
      if (!last.receipt.content_sha256 || last.receipt.content_sha256 === last.source)
        return 'DIRECTOR_PATCH_EMPTY';
      return args.decision === 'REVISE' ? undefined : 'REVISE_THEN_RECHECK';
    }
    if (args.decision === 'ESCALATE') return;
    if (args.decision !== 'ACCEPT' || !clean(last.receipt) || last.receipt.content_sha256 !== last.source)
      return 'UNPATCHED_CLEAN_CHECK_REQUIRED';
  }
  async function afterToolCall({ toolCall, args, result, isError }: AfterToolCallContext) {
    if (toolCall.name !== 'check_director_storyboard') return;
    state.last = undefined;
    if (isError) return;
    const r = result.details as Receipt;
    const { patch, source_sha256 } = object(args);
    if (!r?.check_sha256 || !Array.isArray(r.issues) || typeof source_sha256 !== 'string')
      return feedback({ code: 'INVALID_CHECK_RECEIPT' }, true);
    state.last = { source: source_sha256, patched: patch != null, receipt: r };
    if (patch == null) {
      state.baseline = r;
      if (state.remaining === 0 && !clean(r)) failure = 'DIRECTOR_REPAIR_NO_PROGRESS';
    } else if (!history.some((item) => item.id === toolCall.id)) {
      const baseline = state.baseline;
      const target = object(patch);
      const issue =
        baseline?.issues.find(
          (i) =>
            i.scene_id === target.scene_id && i.slot >= Number(target.start) && i.slot < Number(target.end),
        ) ??
        baseline?.issues.find((i) => i.scene_id === target.scene_id) ??
        baseline?.issues[0];
      if (issue) {
        const diffHash = sha256(canonical(patch));
        const noProgress =
          !r.accepted ||
          r.content_sha256 === source_sha256 ||
          (r.issue_count >= baseline!.issue_count &&
            r.issues.some((i) => i.code === issue.code && location(i) === location(issue))) ||
          history.some((p) => p.sourceSha256 === source_sha256 && p.diffHash === diffHash);
        const progress = {
          sourceSha256: source_sha256,
          code: issue.code,
          location: location(issue),
          diffHash,
          noProgress,
          id: toolCall.id,
        };
        await opts.persist?.(progress);
        history.push(progress);
        if (consecutive()) failure = 'DIRECTOR_REPAIR_NO_PROGRESS';
      }
    }
    if (failure) return { ...feedback({ code: failure }, true), terminate: true };
    if (patch != null && r.content_sha256 === source_sha256)
      return feedback({ code: 'DIRECTOR_PATCH_EMPTY' }, true);
    if (r.issues_truncated)
      return { ...feedback({ ...r, valid: false, hint: 'INCOMPLETE_CHECK' }, true), content: result.content };
  }
  return {
    state,
    validate,
    afterToolCall,
    repairs: () =>
      state.baseline?.issues.flatMap((i) =>
        i.repair
          ? [
              {
                ...i.repair,
                scene_id: i.scene_id,
                slot: i.slot,
                code: i.code,
              },
            ]
          : i.code === 'DIRECTOR_SHOT_SCENE' && i.field === 'scene_id'
            ? [{ scene_id: i.scene_id, slot: i.slot, code: i.code, allowed_fields: ['scene_id'] }]
            : [],
      ) ?? [],
    get failure() {
      return failure;
    },
    finishTurn: () => (failure ? { action: 'end' as const } : undefined),
  };
}
