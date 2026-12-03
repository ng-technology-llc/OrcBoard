import { postJSON } from '../api/client';
import type { ApiPushUnsubscribe } from '../api/gen/actions/push-unsubscribe';
import { makeAction } from './types';

export interface PushUnsubscribeParams {
  endpoint: string;
  [key: string]: unknown;
}

export const pushUnsubscribeAction = makeAction<PushUnsubscribeParams, ApiPushUnsubscribe>({
  id: 'push-unsubscribe',
  endpoint: '/api/push/unsubscribe',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiPushUnsubscribe>('/api/push/unsubscribe', params),
});

export default pushUnsubscribeAction;
