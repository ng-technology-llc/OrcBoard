import { postJSON } from '../api/client';
import type { ApiReply } from '../api/gen/actions/reply';
import { makeAction } from './types';

export interface ReplyParams {
  pane: string;
  text: string;
  [key: string]: unknown;
}

export const replyAction = makeAction<ReplyParams, ApiReply>({
  id: 'reply',
  endpoint: '/api/reply',
  localOnly: false,
  sends: true,
  hasSideEffect: true,
  run: (params) => postJSON<ApiReply>('/api/reply', params),
});

export default replyAction;
