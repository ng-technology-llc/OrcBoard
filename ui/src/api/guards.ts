/**
 * 类型守卫
 * 唯一能收窄 unknown 的地方（登记点，后来的单在末尾加）。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Board, Row, Agent, Lead } from './types';
import type { ErrorBody } from './gen/error';

export const KNOWN_ERROR_CODES = [
  'AnswerConflict',
  'AnswerStale',
  'HeldGone',
  'ReadOnly',
  'BadRequest',
  'NotFound',
  'SendRefused',
  'ServerError',
] as const;

export type KnownErrorCode = (typeof KNOWN_ERROR_CODES)[number];

export function isKnownErrorCode(value: unknown): value is KnownErrorCode {
  if (!isString(value)) return false;
  for (const code of KNOWN_ERROR_CODES) {
    if (code === value) return true;
  }
  return false;
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function isString(value: unknown): value is string {
  return typeof value === 'string';
}

export function isNumber(value: unknown): value is number {
  return typeof value === 'number' && !Number.isNaN(value);
}

export function isBoolean(value: unknown): value is boolean {
  return typeof value === 'boolean';
}

export function isArray(value: unknown): value is unknown[] {
  return Array.isArray(value);
}

export function isBoard(value: unknown): value is Board {
  if (!isRecord(value)) return false;
  return (
    'board' in value &&
    'ui_version' in value &&
    'github' in value &&
    'updated_seconds' in value &&
    'collected_seconds' in value &&
    'started_seconds' in value &&
    'done_since' in value &&
    'error' in value &&
    'error_type' in value &&
    'herdr_state' in value &&
    'infer' in value
  );
}

export function isRow(value: unknown): value is Row {
  if (!isRecord(value)) return false;
  return value.type === 'item';
}

export function isAgent(value: unknown): value is Agent {
  if (!isRecord(value)) return false;
  return value.type === 'agent';
}

export function isLead(value: unknown): value is Lead {
  if (!isRecord(value)) return false;
  return 'name' in value || 'pane' in value || 'status' in value;
}

export function isErrorBody(value: unknown): value is ErrorBody {
  if (!isRecord(value)) return false;
  if (!isString(value.error)) return false;
  if ('code' in value && value.code !== undefined && !isString(value.code)) {
    return false;
  }
  return true;
}

export interface ProblemItem {
  text: string;
  can_ask_lead?: boolean;
  ask_text?: string;
  hint?: string;
  auto_notified_at?: string;
  notice_text?: string;
  throttled?: boolean;
  throttle_text?: string;
}

export function getLeadProblems(lead: unknown, project?: unknown): ProblemItem[] {
  const list: ProblemItem[] = [];

  if (isRecord(lead)) {
    if (Array.isArray(lead.problems)) {
      for (const item of lead.problems) {
        if (isString(item)) {
          list.push({ text: item });
        } else if (isRecord(item) && isString(item.text)) {
          list.push({
            text: item.text,
            can_ask_lead: typeof item.can_ask_lead === 'boolean' ? item.can_ask_lead : undefined,
            ask_text: isString(item.ask_text) ? item.ask_text : undefined,
            hint: isString(item.hint) ? item.hint : undefined,
            auto_notified_at: isString(item.auto_notified_at) ? item.auto_notified_at : undefined,
            notice_text: isString(item.notice_text) ? item.notice_text : undefined,
            throttled: typeof item.throttled === 'boolean' ? item.throttled : undefined,
            throttle_text: isString(item.throttle_text) ? item.throttle_text : undefined,
          });
        }
      }
    } else {
      const health = getLeadHealth(lead);
      if (health?.problems) {
        for (const text of health.problems) {
          list.push({ text });
        }
      }
    }
  }

  if (isRecord(project) && Array.isArray(project.all_agents)) {
    for (const a of project.all_agents) {
      if (isRecord(a) && (a.group === 'anomaly' || isString(a.anomaly))) {
        const text = isString(a.anomaly)
          ? `${isString(a.label) ? a.label : '工人'}：${a.anomaly}`
          : '工人异常';
        list.push({
          text,
          can_ask_lead: true,
          ask_text: `工人出现异常：${text}，请处理。`,
        });
      }
    }
  }

  return list;
}

export interface LeadHealth {
  problems?: string[];
  notice?: string;
  auto_notify?: {
    kind?: string;
    state?: string;
    at?: string;
  }[];
}

export function getLeadHealth(lead: unknown): LeadHealth | null {
  if (!isRecord(lead)) return null;
  const health = lead.health;
  if (!isRecord(health)) return null;
  const problems = Array.isArray(health.problems)
    ? health.problems.filter(isString)
    : undefined;
  const notice = isString(health.notice) ? health.notice : undefined;
  const auto_notify = Array.isArray(health.auto_notify)
    ? health.auto_notify.filter(isRecord).map((item) => ({
        kind: isString(item.kind) ? item.kind : undefined,
        state: isString(item.state) ? item.state : undefined,
        at: isString(item.at) ? item.at : undefined,
      }))
    : undefined;
  return { problems, notice, auto_notify };
}

export function getLeadReportNext(lead: unknown): string[] {
  if (!isRecord(lead)) return [];
  const report = lead.report;
  if (!isRecord(report)) return [];
  if (Array.isArray(report.next)) {
    return report.next.filter(isString);
  }
  return [];
}

/** 领队状况的「提示」只来自 lead.health.notice；后台不输出 raw_status */
export function getLeadNotice(lead: unknown): string | undefined {
  if (!isRecord(lead)) return undefined;
  const health = getLeadHealth(lead);
  if (health?.notice) return health.notice;
  return undefined;
}

/**
 * 领队状况要不要多一行「Herdr 工作区名」：工作区名（label）和项目显示名（name）不一样时才显示，方便对照终端（设计 docs/design/shell.md「项目名」）。
 * 只看看板给的 label、name，不读 lead.raw_status。
 */
export function isWorkspaceNameShown(project: unknown): boolean {
  if (!isRecord(project)) return false;
  const { label, name } = project;
  return isString(label) && label !== '' && isString(name) && name !== '' && label !== name;
}

export function isAwaitingLeadReq(r: unknown): boolean {
  if (!isRecord(r)) return false;
  return r.group === 'awaiting_lead' || r.status === 'awaiting_lead' || r.status_label === '待领队确认';
}

export function getReqProg(r: unknown): string {
  if (!isRecord(r)) return '';
  if (isString(r.prog)) return r.prog;
  if (isString(r.shown_now)) return r.shown_now;
  return '';
}
