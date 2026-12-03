import { postJSON } from '../api/client';
import type { ApiRailPin } from '../api/gen/actions/rail-pin';
import { makeAction } from './types';

/** 与 actions/rail-pin.schema.json 的 $defs.body 一致 */
export interface RailPinParams {
  /** 领队（项目 id，即工作区 id） */
  ws: string;
  /** true 为置顶，false 为取消置顶 */
  pinned: boolean;
  [key: string]: unknown;
}

/** 置顶或取消置顶左栏的一位领队（#1503）。成功后看板缓存失效重新拉取，置顶列表在看板的 rail_pins 里。 */
export const railPinAction = makeAction<RailPinParams, ApiRailPin>({
  id: 'rail-pin',
  endpoint: '/api/rail-pin',
  localOnly: false,
  sends: false,
  hasSideEffect: true,
  run: (params) => postJSON<ApiRailPin>('/api/rail-pin', params),
});

export default railPinAction;
