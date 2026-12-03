/**
 * 「角色与模型」页每组格子下面那行「此刻会用谁」的拼法（#2677）：只照接口 now 的一条结果写，不看表，不自己判断额度。
 * 依据：docs/design/roles-page.md 第 2 节。
 * 不变式：没有类型断言（as const 除外）；不写任何模型 ID 或 agent 名字面量。
 */

import type { NowChoice, NowSkipped } from '../../api/gen/endpoints/roles';
import { modelLabel } from '../../model/modelLabel';
import { clock } from '../../model/time';
import { effortLabel } from './roleView';

export const CHECKING_TEXT = '正在核对此刻会用谁…'; // copy-ok: #2677 单子原文
export const REVIEW_AVOID_TEXT = '派评审时会避开这项工单实现者用的模型，可能改用备用';

export interface NowLineView {
  text: string;
  /** 表里的都用不了：琥珀字 */
  amber: boolean;
}

function skippedReason(item: NowSkipped): string {
  if (item.reason === 'claude-usage') {
    if (item.used_pct === undefined || item.threshold === undefined) return 'Claude 5 小时用量超过设定值';
    return `Claude 5 小时用量 ${item.used_pct}%，超过 ${item.threshold}%`;
  }
  const until = clock(item.until);
  return until ? `${item.agent} 额度用完，到 ${until}` : `${item.agent} 额度用完`;
}

/** 「<模型显示名> · <思考档>」；走账号池的写 agent 名；没有指定模型时写 agent 名 */
function chosen(choice: NowChoice, agent: string): string {
  if (choice.pool === 'account-pool') return `${agent}，派工时从账号池挑账号`;
  const model = choice.model && choice.model !== 'none' ? modelLabel(choice.model) : agent;
  const effort = effortLabel(choice.effort);
  return effort ? `${model} · ${effort}` : model;
}

export function nowLine(choice: NowChoice): NowLineView {
  if (choice.dormant) return { text: '已停用', amber: false };
  // 同一条 Claude 用量会让几个候选都被跳过，原因一样的只写一次
  const reasons = [...new Set((choice.skipped ?? []).map(skippedReason))].join('、');
  if (!choice.agent) {
    return { text: ['表里的都用不了，派工会停下', reasons].filter(Boolean).join('：'), amber: true };
  }
  const who = chosen(choice, choice.agent);
  return { text: reasons ? `${reasons}；现在用 ${who}` : `此刻用 ${who}`, amber: false }; // copy-ok: #2677 单子原文
}
