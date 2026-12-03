import { postJSON } from '../api/client';
import type { ApiHookEvent } from '../api/gen/actions/hook-event';
import { makeAction } from './types';

export interface HookEventParams {
  hook_event_name: string;
  [key: string]: unknown;
}

// 实时推送钩子转发领队事件（#2224）。页面不调用它：钩子在 Claude Code 那边调用，这里只为格式说明配一个动作。
export const hookEventAction = makeAction<HookEventParams, ApiHookEvent>({
  id: 'hook-event',
  endpoint: '/api/hook/event',
  localOnly: true,
  sends: false,
  hasSideEffect: false,
  run: (params) => postJSON<ApiHookEvent>('/api/hook/event', params),
});

export default hookEventAction;
