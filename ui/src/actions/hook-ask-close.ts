import { postJSON } from '../api/client';
import type { ApiHookAskClose } from '../api/gen/actions/hook-ask-close';
import { makeAction } from './types';

export interface HookAskCloseParams {
  id: string;
  by: 'board' | 'terminal' | 'gone';
  [key: string]: unknown;
}

// 答题钩子报告提问结束（#1380）。页面不调用它，由钩子调用。
export const hookAskCloseAction = makeAction<HookAskCloseParams, ApiHookAskClose>({
  id: 'hook-ask-close',
  endpoint: '/api/hook/ask-close',
  localOnly: true,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiHookAskClose>('/api/hook/ask-close', params),
});

export default hookAskCloseAction;
