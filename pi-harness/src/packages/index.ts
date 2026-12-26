import { producer } from './producer/profile.js';
import { screenwriter } from './screenwriter/profile.js';
import { director } from './director/profile.js';
import { art_director } from './art-director/profile.js';
import { continuity_reviewer } from './continuity-reviewer/profile.js';
import { Failure } from '../common.js';

export interface AgentProfile {
  name: string;
  role: string;
  skills: string[];
  reads: string[];
  deliveries: string[];
}
export const AGENT_PACKAGES = Object.freeze({
  producer,
  screenwriter,
  director,
  art_director,
  continuity_reviewer,
});
export type AgentName = keyof typeof AGENT_PACKAGES;
export function getAgentPackage(name: string): AgentProfile {
  if (!Object.hasOwn(AGENT_PACKAGES, name)) throw new Failure('UNKNOWN_AGENT');
  return AGENT_PACKAGES[name as AgentName];
}
export { freezeCandidateSkills as freezeAgentSkills } from './skills-loader.js';
