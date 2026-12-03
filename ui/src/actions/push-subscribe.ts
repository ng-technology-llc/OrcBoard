import { postJSON } from '../api/client';
import type { ApiPushSubscribe } from '../api/gen/actions/push-subscribe';
import { makeAction } from './types';

export interface PushSubscribeParams {
  subscription: {
    endpoint: string;
    keys: {
      p256dh: string;
      auth: string;
    };
  };
  [key: string]: unknown;
}

export const pushSubscribeAction = makeAction<PushSubscribeParams, ApiPushSubscribe>({
  id: 'push-subscribe',
  endpoint: '/api/push/subscribe',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiPushSubscribe>('/api/push/subscribe', params),
});

export default pushSubscribeAction;
