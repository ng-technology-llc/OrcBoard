import { postJSON } from '../api/client';
import type { ApiAnswer } from '../api/gen/actions/answer';
import { makeAction } from './types';

export interface AnswerParams {
  pane: string;
  answers?: Record<string, string>;
  [key: string]: unknown;
}

export const answerAction = makeAction<AnswerParams, ApiAnswer>({
  id: 'answer',
  endpoint: '/api/answer',
  localOnly: false,
  sends: true,
  hasSideEffect: true,
  run: (params) => postJSON<ApiAnswer>('/api/answer', params),
});

export default answerAction;
