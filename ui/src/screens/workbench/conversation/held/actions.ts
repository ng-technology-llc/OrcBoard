import { postJSON } from '../../../../api/client';
import type { ApiComposeUndo } from '../../../../api/gen/actions/compose-undo';
import { makeAction } from '../../../../actions/types';

export interface ComposeUndoParams {
  /** 发件箱条目编号 */
  id: string;
  [key: string]: unknown;
}

/** 撤回窗口（5 秒）内撤回一条答案或按键，不向终端发字；过了窗口服务端回 409 */
export const composeUndoAction = makeAction<ComposeUndoParams, ApiComposeUndo>({
  id: 'compose-undo',
  endpoint: '/api/compose/undo',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiComposeUndo>('/api/compose/undo', params),
});
