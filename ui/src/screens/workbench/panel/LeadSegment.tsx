/**
 * 「工人和需求」面板的「领队」段（#1642）：
 * 要留意的情况一句（看守程序、上下文、异常；有才画，#1646）
 * → 现状一句和简报全文（生成信息、重试、更换模型收进「简报信息 ▸」，#1561）
 * → 领队状况（模型和换模型时刻、上下文 N%、终端页签名、工作区、看守程序）
 * → 领队在做什么（原 ≥2880 停靠栏，现在所有宽度都有）
 * → 设置（异常自动转交、置顶到左栏、更换领队的模型）。
 * 简报、设置、停靠栏的内容沿用 header/Brief（排法在 PanelBrief）、header/LeadSettings、dock/LeadTerminal，本段只排先后。
 * 不变式：除 as const 外没有类型断言；后台字符串经 parts/Text。
 */

import { useEffect, useState, type JSX } from 'react';
import type { Board, Project } from '../../../api/types';
import { Text } from '../../../parts/Text';
import { lazyPart } from '../lazy-part';
import { PanelBrief } from './PanelBrief';
import { LeadMonitorCard } from './LeadMonitorCard';
import type { LeadSettingsProps } from '../header/LeadSettings';
import { LeadTerminal } from '../dock/LeadTerminal';
import { leadAttention, leadStatusRows, type PanelSegment } from './model';
import { modelLabel } from '../../../model/modelLabel';
import './lead-segment.css';

/** 领队设置：和页头共用同一入口 extras 按需下载，免得被 Vite 归进各画面都下的 shared-more（#2558） */
const LeadSettings = lazyPart<LeadSettingsProps>(
  () => import('../extras').then((m) => ({ default: m.LeadSettings })),
  { placeholder: <div data-screen-loading="" hidden /> },
);

/** 这一段的标识（面板、用例按它找这一段的内容） */
const SEGMENT: PanelSegment = 'lead'; // copy-ok: 段的标识，不是界面文字

export interface LeadSegmentProps {
  project?: Project;
  ws: string;
  board?: Board;
  offline: boolean;
  onFilled?: () => void;
}

/** 每分钟取一次当前时刻：看守程序那一行的「N 分钟」 */
function useMinuteClock(): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 60_000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

export function LeadSegment({ project, ws, board, offline, onFilled }: LeadSegmentProps): JSX.Element {
  const now = useMinuteClock();
  const lead = project?.lead ?? null;
  if (!project || !lead) {
    return (
      <div className="lead-panel__segment" data-panel-body={SEGMENT}>
        <p className="lead-panel__empty">这个项目没有领队</p>
      </div>
    );
  }
  const rows = leadStatusRows(project, now);
  const attention = leadAttention(project);
  return (
    <div className="lead-panel__segment" data-panel-body={SEGMENT}>
      {attention.length > 0 ? (
        <p className="lead-panel__attn" data-lead-attn="">
          <span className="lead-panel__attn-mark" aria-hidden="true">
            ▲
          </span>
          <Text>{attention.join(' · ')}</Text>
        </p>
      ) : null}
      <PanelBrief ws={project.id} lead={lead} doneLog={project.done_log} offline={offline} />

      <LeadMonitorCard projectId={project.id} pane={lead.pane} lead={lead} offline={offline} onFilled={onFilled} />

      <section className="lead-panel__group" data-panel-group="lead-status" aria-labelledby="lead-panel-status-title">
        <h3 id="lead-panel-status-title" className="group-title">
          领队状况
        </h3>
        <ul className="group lead-panel__rows">
          <li className="lead-panel__row" data-status-row="state">
            <span className="lead-panel__key">领队</span>
            <span className="lead-panel__val">
              <Text>{lead.label ? `${lead.name} · ${lead.label}` : lead.name}</Text>
            </span>
          </li>
          {rows.map((row) => (
            <li key={row.key} className="lead-panel__row" data-status-row={row.key}>
              <span className="lead-panel__key">
                <Text>{row.label}</Text>
              </span>
              <span className="lead-panel__val">
                <Text>{row.value}</Text>
              </span>
            </li>
          ))}
        </ul>
      </section>

      <section className="lead-panel__group lead-panel__doing" data-panel-group="lead-doing">
        <LeadTerminal ws={ws} />
      </section>

      <section className="lead-panel__group" data-panel-group="settings" aria-labelledby="lead-panel-settings-title">
        <h3 id="lead-panel-settings-title" className="group-title">
          设置
        </h3>
        <div className="group lead-panel__settings">
          {/* 「领队的模型」那一行和上面领队状况用同一个显示名（#1666） */}
          <LeadSettings
            board={board}
            ws={project.id}
            lead={lead.model ? { ...lead, model: modelLabel(lead.model) } : lead}
            offline={offline}
            onModelChosen={() => undefined}
          />
        </div>
      </section>
    </div>
  );
}

export default LeadSegment;
