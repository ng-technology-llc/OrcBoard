import { postJSON } from '../api/client';
import type { ApiAutoNotify } from '../api/gen/actions/auto-notify';
import { makeAction } from './types';

export interface AutoNotifyParams {
  enabled: boolean;
  [key: string]: unknown;
}

export const autoNotifyAction = makeAction<AutoNotifyParams, ApiAutoNotify>({
  id: 'auto-notify',
  endpoint: '/api/auto-notify',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiAutoNotify>('/api/auto-notify', params),
});

export default autoNotifyAction;
