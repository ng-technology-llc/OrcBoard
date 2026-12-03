import { postJSON } from '../api/client';
import type { ApiFocus } from '../api/gen/actions/focus';
import { makeAction } from './types';

export interface FocusParams {
  pane: string;
  [key: string]: unknown;
}

export const focusAction = makeAction<FocusParams, ApiFocus>({
  id: 'focus',
  endpoint: '/api/focus',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiFocus>('/api/focus', params),
});

export default focusAction;
