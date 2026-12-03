import { postJSON } from '../api/client';
import type { ApiComposeHold } from '../api/gen/actions/compose-hold';
import { makeAction } from './types';

export interface ComposeHoldParams {
  pane: string;
  op: 'add' | 'edit' | 'withdraw';
  text?: string;
  /** 要改或撤回的条目编号；add 时可由页面给出，同一编号重复提交只算一次 */
  id?: string;
  [key: string]: unknown;
}

export const composeHoldAction = makeAction<ComposeHoldParams, ApiComposeHold>({
  id: 'compose-hold',
  endpoint: '/api/compose/hold',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiComposeHold>('/api/compose/hold', params),
});

export default composeHoldAction;
