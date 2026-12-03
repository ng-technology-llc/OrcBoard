import { postJSON } from '../api/client';
import type { ApiAnswerDismiss } from '../api/gen/actions/answer-dismiss';
import { makeAction } from './types';

export interface AnswerDismissParams {
  pane: string;
  question_id: string;
  action: 'dismiss' | 'undismiss';
  [key: string]: unknown;
}

export const answerDismissAction = makeAction<AnswerDismissParams, ApiAnswerDismiss>({
  id: 'answer-dismiss',
  endpoint: '/api/answer-dismiss',
  localOnly: false,
  sends: true,
  hasSideEffect: true,
  run: (params) => postJSON<ApiAnswerDismiss>('/api/answer-dismiss', params),
});

export default answerDismissAction;
