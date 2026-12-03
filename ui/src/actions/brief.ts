import { postJSON } from '../api/client';
import type { ApiBrief } from '../api/gen/actions/brief';
import { makeAction } from './types';

export interface BriefParams {
  pane: string;
  since?: number | string | null;
  [key: string]: unknown;
}

export const briefAction = makeAction<BriefParams, ApiBrief>({
  id: 'brief',
  endpoint: '/api/brief',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiBrief>('/api/brief', params),
});

export default briefAction;
