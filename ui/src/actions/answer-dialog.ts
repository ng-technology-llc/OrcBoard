import { postJSON } from '../api/client';
import type { ApiAnswerDialog } from '../api/gen/actions/answer-dialog';
import { makeAction } from './types';

export interface AnswerDialogParams {
  pane: string;
  tool_id: string;
  /** 终端对话框：所选选项下标 */
  option?: number;
  /** 钩子题：题目原文 → 所选标签（或自己写的原文），没答的题不出现 */
  answers?: Record<string, string>;
  /** 钩子题不答：chat（改用对话答复领队）或 skip（直接跳过）；与 option、answers 三选一 */
  decline?: 'chat' | 'skip';
  /** 条目编号（页面生成），同一编号重复提交只算一次（后台 /api/answer-dialog 读它） */
  item_id?: string;
  [key: string]: unknown;
}

export const answerDialogAction = makeAction<AnswerDialogParams, ApiAnswerDialog>({
  id: 'answer-dialog',
  endpoint: '/api/answer-dialog',
  localOnly: false,
  sends: true,
  hasSideEffect: true,
  run: (params) => postJSON<ApiAnswerDialog>('/api/answer-dialog', params),
});

export default answerDialogAction;
