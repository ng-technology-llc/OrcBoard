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
export type { ApiLeadInspect } from './gen/actions/lead-inspect';
export type { ApiLeadMonitor } from './gen/actions/lead-monitor';

import type { Row, Agent, Lead } from './gen/board';
export type ProjectRow = Row | Agent;
export type LeadHealthData = NonNullable<Lead>['health'];
export type LeadMonitor = NonNullable<LeadHealthData['monitor']>;
export type LeadMonitorReason = LeadMonitor['reasons'][number];
export type LeadMonitorLevel = LeadMonitor['level'];
export type InspectStatus = LeadMonitor['inspect_status'];
