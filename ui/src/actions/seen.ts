import { postJSON } from '../api/client';
import type { ApiSeen } from '../api/gen/actions/seen';
import { makeAction } from './types';

export interface SeenParams {
  pane: string;
  [key: string]: unknown;
}

export const seenAction = makeAction<SeenParams, ApiSeen>({
  id: 'seen',
  endpoint: '/api/seen',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiSeen>('/api/seen', params),
});

export default seenAction;
