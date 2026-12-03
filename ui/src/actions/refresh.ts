import { postJSON } from '../api/client';
import type { ApiRefresh } from '../api/gen/actions/refresh';
import { makeAction } from './types';

export interface RefreshParams {
  ws?: string;
  force?: boolean;
  [key: string]: unknown;
}

export const refreshAction = makeAction<RefreshParams, ApiRefresh>({
  id: 'refresh',
  endpoint: '/api/refresh',
  localOnly: false,
  sends: false,
  hasSideEffect: false,
  run: (params) => postJSON<ApiRefresh>('/api/refresh', params),
});

export default refreshAction;
