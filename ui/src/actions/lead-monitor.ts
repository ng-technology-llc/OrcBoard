import { postJSON } from '../api/client';
import type { ApiLeadMonitor } from '../api/gen/actions/lead-monitor';
import { makeAction } from './types';

export type LeadMonitorActionKind = 'pause' | 'resume' | 'ignore' | 'handover';

export interface LeadMonitorParams {
  project: string;
  action: LeadMonitorActionKind;
  pause_merge?: boolean;
  reason_key?: string;
  [key: string]: unknown;
}

export const leadMonitorAction = makeAction<LeadMonitorParams, ApiLeadMonitor>({
  id: 'lead-monitor',
  endpoint: '/api/lead-monitor',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiLeadMonitor>('/api/lead-monitor', params),
});

export default leadMonitorAction;
