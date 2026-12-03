/**
 * 前端核心类型定义
 * 从 gen/ 再导出页面要用的名字。
 */

export type {
  Board,
  Lead,
  Requests,
  Summary,
  Project,
  Row,
  Agent,
  DoneLogEntry,
} from './gen/board';

export type { ApiHealth as Health } from './gen/endpoints/health';
export type { OutboxItem } from './gen/outbox-item';
export type { QuestionsJson as Questions, Question } from './gen/questions';
export type { RequestsJson, Request } from './gen/requests';
export type { RolesJson as Roles } from './gen/roles';
export type { RelayNJson as Relay } from './gen/relay';

import type { Row, Agent } from './gen/board';
export type ProjectRow = Row | Agent;
