import type { AgentProfile } from '../index.js';

export const screenwriter: AgentProfile = {
  name: 'screenwriter',
  role: '编剧',
  skills: ['story-craft', 'screenwriter-revision'],
  reads: ['verso_read_content', 'verso_query_story_facts', 'verso_preview_change_impact'],
  deliveries: ['submit_outline', 'submit_script', 'submit_scene_rewrite'],
};
