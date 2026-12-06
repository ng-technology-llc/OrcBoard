import { postJSON } from '../api/client';
import type { ApiLeadInspect } from '../api/gen/actions/lead-inspect';
import { makeAction } from './types';

export interface LeadInspectParams {
  project: string;
  [key: string]: unknown;
}

export const leadInspectAction = makeAction<LeadInspectParams, ApiLeadInspect>({
  id: 'lead-inspect',
  endpoint: '/api/lead-inspect',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiLeadInspect>('/api/lead-inspect', params),
});

export default leadInspectAction;
