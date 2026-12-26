import type { AgentProfile } from '../index.js';

export const continuity_reviewer: AgentProfile = {
  name: 'continuity_reviewer',
  role: '连续性审查',
  skills: ['continuity-review', 'video-temporal-review'],
  reads: [
    'verso_read_content',
    'verso_query_story_facts',
    'verso_read_shot_context',
    'verso_read_visual_references',
    'verso_read_review_evidence',
  ],
  deliveries: ['submit_continuity_report', 'submit_temporal_report'],
};
