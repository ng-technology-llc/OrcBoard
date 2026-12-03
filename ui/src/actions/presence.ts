import { postJSON } from '../api/client';
import type { ApiPresence } from '../api/gen/actions/presence';
import { makeAction } from './types';

export interface PresenceParams {
  visible: boolean;
  [key: string]: unknown;
}

export const presenceAction = makeAction<PresenceParams, ApiPresence>({
  id: 'presence',
  endpoint: '/api/presence',
  localOnly: false,
  sends: false,
  hasSideEffect: false,
  run: (params) => postJSON<ApiPresence>('/api/presence', params),
});

export default presenceAction;
