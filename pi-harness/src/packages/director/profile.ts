import type { AgentProfile } from '../index.js';

export const director: AgentProfile = {
  name: 'director',
  role: '导演分镜',
  skills: ['director-shot-planning', 'shot-continuity', 'performance-blocking', 'storyboard-repair'],
  reads: [
    'verso_read_content',
    'verso_query_story_facts',
    'verso_read_shot_context',
    'verso_read_visual_references',
    'verso_preview_change_impact',
  ],
  deliveries: ['submit_director_plan', 'submit_scene_draft', 'submit_revision_decision'],
};
