import type { BeforeToolCallContext, AfterToolCallContext } from '@earendil-works/pi-agent-core';
import { canonical, object, sha256, type Data } from '../common.js';

export interface Repair {
  scene_id: string;
  slot: number;
  allowed_fields: string[];
  linked_fields?: string[];
  linked_slots?: number[];
  code?: string;
}
export interface Scene {
  scene_id: string;
  shots: Data[];
}
export interface Patch extends Scene {
  start: number;
  end: number;
}
function changes(previous: unknown, next: unknown, path = ''): string[] {
  if (canonical(previous) === canonical(next)) return [];
  if (
    !previous ||
    !next ||
    typeof previous !== 'object' ||
    typeof next !== 'object' ||
    Array.isArray(previous) !== Array.isArray(next)
  )
    return [path];
  return [...new Set([...Object.keys(previous), ...Object.keys(next)])].flatMap((k) =>
    changes((previous as Data)[k], (next as Data)[k], path ? path + '.' + k : k),
  );
}
// A checked duration or missing line can require a local insert, deletion or split.
// Reuse a frozen shot's cast, asset bindings, scene identity and continuity exactly.
function structuralRepair(patch: Patch, scene: Scene, before: Data[], repairs: Repair[]) {
  const { start, shots } = patch;
  const grants = repairs.filter(
    (r) => r.scene_id === scene.scene_id && (r.slot === start || r.linked_slots?.includes(start)),
  );
  const duration = grants.some((r) => r.allowed_fields.includes('duration_ms'));
  const dialogue = grants.some((r) => r.allowed_fields.includes('dialogue_line_ids'));
  const template = before[0] ?? scene.shots[start];
  if (
    !template ||
    template.scene_id !== scene.scene_id ||
    template.continuity_mode === 'continuous' ||
    object(template.motion).continuity_mode === 'continuous' ||
    template.performance
  )
    return false;
  const compatible = (item: Data) =>
    changes(template, item).every(
      (key) =>
        ['shot_no', 'duration_ms', 'visual_description'].includes(key) ||
        (dialogue && /^dialogue_line_ids(\.\d+)?$/.test(key)),
    );
  if (!before.length && shots.length === 1 && duration && dialogue) return compatible(shots[0]);
  if (before.length !== 1) return false;
  if (
    shots.length === 0 &&
    duration &&
    scene.shots.length > 1 &&
    Array.isArray(template.dialogue_line_ids) &&
    !template.dialogue_line_ids.length
  ) {
    // Only remove a locally duplicated shot. Do not drop a unique binding or action.
    return [scene.shots[start - 1], scene.shots[start + 1]].some(
      (neighbor) =>
        neighbor && changes(template, neighbor).every((k) => k === 'duration_ms' || k === 'shot_no'),
    );
  }
  return (
    shots.length === 2 &&
    dialogue &&
    shots.every(compatible) &&
    Number(shots[0].duration_ms) + Number(shots[1].duration_ms) === template.duration_ms
  );
}

export function guardPatch(patch: Patch, scenes: Scene[], repairs: Repair[]) {
  const scene = scenes.find((s) => s.scene_id === patch.scene_id);
  if (
    !scene ||
    !Number.isInteger(patch.start) ||
    !Number.isInteger(patch.end) ||
    patch.start < 0 ||
    patch.end < patch.start ||
    patch.end > scene.shots.length ||
    !Array.isArray(patch.shots)
  )
    return 'DIRECTOR_PATCH_SCOPE';
  const before = scene.shots.slice(patch.start, patch.end);
  if (canonical(before) === canonical(patch.shots)) return 'DIRECTOR_PATCH_EMPTY';
  if (before.length !== patch.shots.length) {
    if (structuralRepair(patch, scene, before, repairs)) return;
    return 'DIRECTOR_PATCH_SCOPE: preserve targeted slots';
  }
  for (const [i, shot] of patch.shots.entries()) {
    const old = before[i] ?? {};
    if (shot.scene_id !== undefined && shot.scene_id !== patch.scene_id)
      return 'DIRECTOR_IMMUTABLE: scene_id';
    const slot = patch.start + i;
    const allowed = new Set<string>();
    for (const r of repairs) {
      if (r.scene_id !== patch.scene_id) continue;
      if (r.slot === slot) {
        for (const key of r.allowed_fields) allowed.add(key);
        for (const key of r.linked_fields ?? []) if (key !== 'dialogue_line_ids') allowed.add(key);
      } else if (r.linked_slots?.includes(slot)) {
        if (r.allowed_fields.includes('dialogue_line_ids')) allowed.add('dialogue_line_ids');
        for (const key of r.linked_fields ?? []) {
          if (key !== 'dialogue_line_ids') allowed.add(key);
        }
      }
    }
    for (const key of changes(old, shot)) {
      if (
        key === 'scene_id' &&
        shot.scene_id === scene.scene_id &&
        repairs.some(
          (r) =>
            r.scene_id === scene.scene_id &&
            r.slot === slot &&
            r.code === 'DIRECTOR_SHOT_SCENE' &&
            r.allowed_fields.includes(key),
        )
      )
        continue;
      const value = (item: Data) =>
        key.split('.').reduce<unknown>((v, k) => (v as Data | undefined)?.[k], item);
      if (
        /(^|\.)(scene_id|[^.]*asset[^.]*|[^.]*version_id)(\.|$)/.test(key) ||
        (key.endsWith('continuity_mode') &&
          value(old) === 'continuous' &&
          value(shot) === 'independent') ||
        (key.startsWith('dialogue_line_ids') && !allowed.has('dialogue_line_ids'))
      )
        return 'DIRECTOR_IMMUTABLE: ' + key;
      if (repairs.length && !allowed.has(key) && !allowed.has(key.replace(/\.\d+$/, '')))
        return 'DIRECTOR_FIELD_DENIED: ' + key + ' allowed=' + [...allowed].join(',');
    }
  }
}

export function createAuthorityGuard(opts: {
  active: () => boolean;
  stopped: () => boolean;
  deduplicateReads: ReadonlySet<string>;
  scenes: Scene[];
  repairs: () => Repair[];
  reads?: Record<string, string>;
  validate?: (name: string, args: Data) => string | undefined;
}) {
  const reads = new Map(Object.entries(opts.reads ?? {}));
  const resource = (name: string, args: unknown) => sha256(canonical([name, args]));
  const key = (name: string, args: unknown, version: string) => sha256(canonical([name, args, version]));
  return {
    snapshot: () => Object.fromEntries(reads),
    async beforeToolCall({ toolCall, args }: BeforeToolCallContext, signal?: AbortSignal) {
      if (!opts.active() || signal?.aborted || opts.stopped())
        return { block: true, terminate: true, reason: 'EXECUTION_FENCED' };
      const name = toolCall.name;
      const version = reads.get(resource(name, args));
      const prior = version && reads.get(key(name, args, version));
      if (opts.deduplicateReads.has(name) && prior)
        return { block: true, reason: 'Use the unchanged tool result ' + prior };
      const data = object(args);
      if (
        data.patch != null &&
        (name === 'check_director_storyboard' || name === 'submit_revision_decision')
      ) {
        const reason = guardPatch(data.patch as Patch, opts.scenes, opts.repairs());
        if (reason) return { block: true, reason };
      }
      const reason = opts.validate?.(name, data);
      if (reason) return { block: true, reason };
    },
    remember({ toolCall: { name, id }, args, isError, result }: AfterToolCallContext) {
      if (!opts.deduplicateReads.has(name)) return;
      const ref = resource(name, args);
      const details = object(result.details);
      const version = details.version_sha256;
      const previous = reads.get(ref);
      if (previous) reads.delete(key(name, args, previous));
      reads.delete(ref);
      if (
        isError ||
        details.status === 'PENDING_EXTERNAL' ||
        typeof version !== 'string' ||
        !/^[a-f0-9]{64}$/.test(version)
      )
        return;
      reads.set(ref, version);
      reads.set(key(name, args, version), id);
    },
  };
}
