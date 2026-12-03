/**
 * 「工人和需求」面板「领队」段里的简报（#1642，#1561）：正文一直全文显示，没有「展开 ▸」；
 * 生成信息（生成中、失败与重试、整理时刻、署名、更换模型、用量、重新生成进度）收进「简报信息 ▸」，点开才列。
 * 状态和署名沿用 header/Brief 的 useBriefState、creditOf，本文件只管排法；放在面板目录里，不进工作台首屏（#1298 的余量）。
 * 不变式：除 as const 外没有类型断言；后台字符串经 parts/Text。
 */

import { useId, useState, type JSX, type ReactNode } from 'react';
import { clock } from '../../../model/time';
import { Text } from '../../../parts/Text';
import { ModelPicker } from '../header/ModelPicker';
import { Thinking, creditOf, decisionBlock, useBriefState, type BriefProps } from '../header/Brief';
import { coveredLabel, recentDoneCount, recentDoneHref, usageText, type GenerationView, type LeadData, type LeadReport } from '../header/view';

export function PanelBrief({ ws, lead, doneLog, offline = false }: Omit<BriefProps, 'expanded' | 'onToggleExpanded'>): JSX.Element {
  const [infoOpen, setInfoOpen] = useState(false);
  const [gen, notice, retryError] = useBriefState(lead, offline);
  const report: LeadReport | null = lead.report ?? null;
  const toggleInfo = () => setInfoOpen((v) => !v);

  if (report === null || report.no_brief === true) {
    return (
      <section className="wb-brief wb-brief--panel" aria-label="领队简报">
        {gen.active && !gen.failed ? <Thinking label="正在生成简报…" /> : null}
        {!gen.active || gen.failed ? <p className="wb-brief-none">简报未生成</p> : null}
        {decisionBlock(ws, lead)}
        {notice ? (
          <InfoFold open={infoOpen} onToggle={toggleInfo}>
            {notice}
          </InfoFold>
        ) : null}
      </section>
    );
  }

  const r = report;
  const updating = gen.active && !gen.failed;
  const recent = recentDoneCount(r, doneLog);
  const usage = usageText(r);
  const modelCredit = creditOf(r);
  const runningNotice = runningNoticeOf(lead, gen);

  return (
    <section className={['wb-brief', 'wb-brief--panel', updating ? 'is-updating' : ''].filter(Boolean).join(' ')} aria-label="领队简报">
      <div className={updating ? 'wb-brief-body is-stale' : 'wb-brief-body'}>
        {/* 面板「领队」段最上面的现状一句就是简报的标题句，不另写一遍 */}
        <p className="wb-brief-headline" data-lead-now="">
          <Text>{r.headline ?? ''}</Text>
          {lead.status === 'working' ? <span className="wb-writing"> 正在生成…</span> : null}
        </p>
        {recent > 0 ? (
          <a className="wb-link wb-recent" href={recentDoneHref(ws)}>
            最近完成 {recent} 项 ↓
          </a>
        ) : null}
        {decisionBlock(ws, lead)}
      </div>
      <InfoFold open={infoOpen} onToggle={toggleInfo}>
        {notice}
        {updating ? (
          <div className="wb-brief-updating">
            <Thinking label={updatingLabelOf(r)} />
          </div>
        ) : null}
        {retryError ? (
          <p className="wb-brief-notice" role="alert">
            <Text>{retryError}</Text>
          </p>
        ) : null}
        <ul className="wb-brief-info">
          <li className="wb-brief-time">{coveredLabel(r.covered_at)}</li>
          {modelCredit ? <li>{modelCredit}</li> : null}
          <li>
            <ModelPicker
              triggerLabel="更换模型"
              currentName={r.model ?? null}
              triggerClassName="wb-link"
              disabled={offline}
            />
          </li>
          {usage ? <li className="wb-usage">{usage}</li> : null}
          {runningNotice ? (
            <li className="wb-running">
              <Text>{runningNotice}</Text>
            </li>
          ) : null}
        </ul>
      </InfoFold>
    </section>
  );
}

/** 重新生成的进度一句（正在生成、换了模型等着生成）；都不是返回 null（页头那份在 header/Brief 里内联，那份进工作台首屏，#1298 的余量） */
function runningNoticeOf(lead: LeadData, gen: GenerationView): string | null {
  if (!gen.failed && lead.report_status?.state === 'running') {
    return `正在由 ${lead.report_status.model || 'AI'} 重新生成 · 已用 ${gen.sinceSeconds ?? 0} 秒`;
  }
  if (!gen.failed && lead.report_status?.state === 'queued' && lead.report_status.reason === 'model_changed') {
    return `已更换为 ${lead.report_status.model || 'AI'}，等待重新生成`;
  }
  return null;
}

/** 更新中那一句：基于哪个时刻之前的对话 */
function updatingLabelOf(r: LeadReport): string {
  const basis = clock(r.covered_at);
  return basis ? `更新中：基于 ${basis} 之前的对话` : '更新中：基于之前的对话';
}

/** 「简报信息 ▸」：整行可点的折叠入口，点开在原位列生成信息（#1561） */
function InfoFold({ open, onToggle, children }: { open: boolean; onToggle: () => void; children: ReactNode }) {
  const id = useId();
  return (
    <div className="wb-brief-infofold">
      <button
        type="button"
        className="more-row wb-brief-info-toggle"
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        onClick={(e) => {
          e.currentTarget.focus();
          onToggle();
        }}
      >
        <span className="fold-label">简报信息</span> <span className="fold-arrow">{open ? '▾' : '▸'}</span>
      </button>
      {open ? (
        <div className="wb-brief-info-body" id={id}>
          {children}
        </div>
      ) : null}
    </div>
  );
}

export default PanelBrief;
