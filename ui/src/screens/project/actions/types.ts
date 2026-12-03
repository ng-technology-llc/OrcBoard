/**
 * 项目页动作类型定义与辅助函数
 */

import type { Row } from '../../../api/types';

export const ACTION_COOLDOWN_MS = 450;
export const OFFLINE_REASON = '无法连接看板服务，暂不能操作';

export interface ProjectActionsBlockProps {
  ws: string;
  disabled?: boolean;
  initialRows?: Row[];
  cooldownMs?: number;
  onActionComplete?: (action: string, id: string) => void;
}

export interface InPlaceFeedback {
  id: string;
  kind: 'task';
  action: string;
  message: string;
  item: Row;
}
