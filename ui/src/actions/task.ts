import { postJSON } from '../api/client';
import type { ApiTask } from '../api/gen/actions/task';
import { makeAction } from './types';

export interface TaskParams {
  ws: string;
  id: string;
  action: 'done' | 'delete' | 'undo';
  [key: string]: unknown;
}

export const taskAction = makeAction<TaskParams, ApiTask>({
  id: 'task',
  endpoint: '/api/task',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiTask>('/api/task', params),
});

export default taskAction;
