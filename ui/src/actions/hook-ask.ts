import { postJSON } from '../api/client';
import type { ApiHookAsk } from '../api/gen/actions/hook-ask';
import { makeAction } from './types';

export interface HookAskParams {
  id: string;
  pane: string;
  [key: string]: unknown;
}

// 答题钩子登记提问（#1380）。页面不调用它：钩子在 Claude Code 那边调用，这里只为格式说明配一个动作。
export const hookAskAction = makeAction<HookAskParams, ApiHookAsk>({
  id: 'hook-ask',
  endpoint: '/api/hook/ask',
  localOnly: true,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiHookAsk>('/api/hook/ask', params),
});

export default hookAskAction;
