import type { AgentProfile } from '../index.js';

export const producer: AgentProfile = {
  name: 'producer',
  role: '制片协调',
  skills: ['producer-planning'],
  reads: ['verso_read_production_status', 'verso_read_review_evidence', 'verso_preview_change_impact'],
  deliveries: ['submit_producer_plan'],
};
