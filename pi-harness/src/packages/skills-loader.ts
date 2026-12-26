import { readFileSync, realpathSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { join } from 'node:path';
import { parse } from 'yaml';
import { obj, oneOf } from '@earendil-works/pi-schema';
import type { AgentTool } from '@earendil-works/pi-agent-core';
import { Failure, feedback, sha256 } from '../common.js';
import { getAgentPackage } from './index.js';

const root = realpathSync(fileURLToPath(new URL('.', import.meta.url)));
const shared = 'approved-version-evidence';
export type Skill = Readonly<{ name: string; description: string; sha256: string; core: boolean }>;

export function parseSkill(name: string, source: string) {
  const text = source.replaceAll('\r\n', '\n');
  const match = /^---\n([\s\S]+?)\n---\n([\s\S]+)$/.exec(text);
  if (Buffer.byteLength(text) > 16384 || !match || !match[2].trim()) throw new Failure('INVALID_SKILL');
  const meta = parse(match[1], { maxAliasCount: 0 });
  if (
    !/^[a-z0-9]+(-[a-z0-9]+)*$/.test(name) ||
    meta?.name !== name ||
    typeof meta.description !== 'string' ||
    !meta.description.trim() ||
    [...meta.description].length > 1024
  )
    throw new Failure('INVALID_SKILL');
  return { name, description: meta.description as string, sha256: sha256(text), text };
}

function read(agent: string, name: string) {
  const profile = getAgentPackage(agent);
  if (name !== shared && !profile.skills.includes(name)) throw new Failure('SKILL_DENIED');
  const path = join(
    root,
    name === shared ? 'shared' : agent.replaceAll('_', '-'),
    'skills',
    name,
    'SKILL.md',
  );
  if (realpathSync(path) !== path) throw new Failure('SKILL_DENIED');
  return parseSkill(name, readFileSync(path, 'utf8'));
}

export function freezeCandidateSkills(
  agent: string,
  stage: string,
  phase: string,
  options: { performance?: boolean } = {},
) {
  const { skills } = getAgentPackage(agent);
  const core = new Set([shared]);
  if (agent !== 'director' || phase === 'PLANNING_ONLY') core.add(skills[0]);
  if (stage === 'rewrite') core.add('screenwriter-revision');
  if (phase === 'CHECK_DIRECTOR') core.add('storyboard-repair');
  if (phase === 'DIRECT_WORKING_SCENE' || phase === 'CHECK_DIRECTOR') core.add('shot-continuity');
  if (options.performance) core.add('performance-blocking');
  if (stage === 'temporal_review' || phase === 'VIDEO_TEMPORAL_REVIEW') core.add('video-temporal-review');
  return Object.freeze(
    [shared, ...skills].map((name) => {
      const { description, sha256 } = read(agent, name);
      return Object.freeze({ name, description, sha256, core: core.has(name) });
    }),
  );
}
export function loadSkill(agent: string, manifest: readonly Skill[], name: string) {
  const frozen = manifest.find((s) => s.name === name);
  if (!frozen) throw new Failure('SKILL_DENIED');
  const loaded = read(agent, name);
  if (loaded.sha256 !== frozen.sha256) throw new Failure('SKILL_HASH_MISMATCH');
  return loaded.text;
}
export function skillTool(agent: string, manifest: readonly Skill[]): AgentTool<any> {
  return {
    name: 'load_skill',
    label: 'Skill',
    description: '读取本轮冻结的创作规范',
    parameters: obj({ name: oneOf(manifest.map((s) => s.name)) }),
    async execute(_, { name }) {
      return feedback({ name, instructions: loadSkill(agent, manifest, name) });
    },
  };
}
