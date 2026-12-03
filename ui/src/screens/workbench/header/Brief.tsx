/**
 * 领队简报：现状标题、生成与更新状态、失败与超时的旧内容保留、底部署名。
 * 不渲染独立的「已完成」「下一步」区块；最近完成只给一个链接，去工单页本项目近 7 天关闭的列表（`recentDoneHref`）。
 * 1280–1919 宽（#1154）：简报正文默认收起（现状一句话已在页头里），只留一行链接，后面接「展开 ▸」；
 * 收起和按钮的显示只由 header.css 的媒体查询决定，其他宽度排法不变。
 */

import { useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { postJSON } from '../../../api/client';
import { BOARD_QUERY_KEY } from '../../../api/board';
import type { LeadData } from './view';
import { clock } from '../../../model/time';
import { ModelName } from '../../../parts/tags';
import { Text } from '../../../parts/Text';
import { ModelPicker } from './ModelPicker';
import {
  coveredLabel,
  decisionItems,
  fallbackView,
  generationView,
  recentDoneCount,
  recentDoneHref,
  usageText,
  type LeadReport,
} from './view';

export interface BriefProps {
  ws: string;
  lead: LeadData;
  /** 本项目的账本（项目的 `done_log`）：「最近完成 N 项」按它数，与成果页同一个窗口 */
  doneLog?: readonly unknown[] | null;
  /** 断线：会失败的动作全部停用 */
  offline?: boolean;
  /** 简报正文是否展开；不传时由本组件自己记 */
  expanded?: boolean;
  onToggleExpanded?: () => void;
}

/** 思考中的动效标记；减少动态效果时由样式关掉动画。 */
export function Thinking({ label }: { label: string }) {
  return (
    <span className="wb-thinking">
      <span className="wb-thinking-mark" aria-hidden="true" />
      <span>{label}</span>
    </span>
  );
}

/**
 * 简报两种排法共用的状态：每秒的时钟、生成状态（重试中算生成中）、失败提示和「重试」、重试失败的原因。
 * 页头和右栏用 Brief；「工人和需求」面板用 panel/PanelBrief（#1642），面板那一份不进工作台首屏。
 * 返回 [生成状态, 失败提示, 重试失败的原因]（用数组不用对象，少进首屏几个字段名，#1298 的余量）。
 */
export function useBriefState(lead: LeadData, offline: boolean) {
  const [now, setNow] = useState(() => Date.now());
  const [retrying, setRetrying] = useState(false);
  const [retryError, setRetryError] = useState<string | null>(null);
  const queryClient = useQueryClient();

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  const serverView = generationView(lead, now);
  // 重试中：立刻转入生成状态，忽略旧的失败信息，直到后台回包。
  const gen = retrying
    ? { ...serverView, active: true, failed: false, reason: '', timedOut: false }
    : serverView;
  const report = lead.report;

  async function retry() {
    setRetrying(true);
    setRetryError(null);
    try {
      await postJSON('/api/brief', { pane: lead.pane });
      await queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
    } catch (err) {
      setRetryError(err instanceof Error ? `重试失败：${err.message}` : '重试失败');
    } finally {
      setRetrying(false);
    }
  }

  const notice =
    gen.failed && !retrying ? (
      <div className="wb-brief-notice" role="status">
        <span>
          <Text>{report && !report.no_brief ? `${gen.reason}，旧简报仍在显示` : gen.reason}</Text>
        </span>{' '}
        <button type="button" className="wb-link" disabled={offline || retrying} onClick={() => void retry()}>
          重试
        </button>
      </div>
    ) : null;

  return [gen, notice, retryError] as const;
}

/** 署名：由哪个模型生成；备用模型顶上时写明原模型失败和原因。两种排法共用 */
export function creditOf(r: LeadReport) {
  const fallback = fallbackView(r);
  return fallback ? (
    <span className="wb-credit is-fallback">
      <span aria-hidden="true">▲ </span>
      <Text>
        {r.model
          ? `${fallback.from} 运行失败，当前由 ${r.model} 生成`
          : `${fallback.from} 运行失败，由备用模型生成`}
      </Text>
      {fallback.error ? (
        <span className="wb-credit-reason">
          {' '}
          <Text>{`原因：${fallback.error}`}</Text>
        </span>
      ) : null}
    </span>
  ) : r.model ? (
    <span className="wb-credit">
      由 <ModelName model={r.model} /> 生成
    </span>
  ) : null;
}

export function Brief({ ws, lead, doneLog, offline = false, expanded: expandedProp, onToggleExpanded }: BriefProps) {
  const [ownExpanded, setOwnExpanded] = useState(false);
  const expanded = expandedProp ?? ownExpanded;
  const toggleExpanded = onToggleExpanded ?? (() => setOwnExpanded((v) => !v));
  const [gen, notice, retryError] = useBriefState(lead, offline);
  const report: LeadReport | null = lead.report ?? null;
  const working = lead.status === 'working';

  if (report === null || report.no_brief === true) {
    return (
      <section className="wb-brief" aria-label="领队简报">
        {notice}
        {gen.active && !gen.failed ? <Thinking label="正在生成简报…" /> : null}
        {!gen.active && !gen.failed ? <p className="wb-brief-none">简报未生成</p> : null}
        {decisionBlock(ws, lead)}
      </section>
    );
  }

  const r = report;
  const updating = gen.active && !gen.failed;
  const headline = r.headline ?? '';
  const recent = recentDoneCount(r, doneLog);
  const usage = usageText(r);
  const timeLabel = coveredLabel(r.covered_at);
  const modelCredit = creditOf(r);

  let runningNotice: string | null = null;
  if (!gen.failed && lead.report_status?.state === 'running') {
    runningNotice = `正在由 ${lead.report_status.model || 'AI'} 重新生成 · 已用 ${gen.sinceSeconds ?? 0} 秒`;
  } else if (!gen.failed && lead.report_status?.state === 'queued' && lead.report_status.reason === 'model_changed') {
    runningNotice = `已更换为 ${lead.report_status.model || 'AI'}，等待重新生成`;
  }

  const basis = clock(r.covered_at);
  const updatingLabel = basis ? `更新中：基于 ${basis} 之前的对话` : '更新中：基于之前的对话';

  return (
    <section
      className={['wb-brief', updating ? 'is-updating' : '', expanded ? '' : 'is-collapsed'].filter(Boolean).join(' ')}
      aria-label="领队简报"
    >
      {notice}
      {updating ? (
        <div className="wb-brief-updating">
          <Thinking label={updatingLabel} />
        </div>
      ) : null}
      {retryError ? (
        <p className="wb-brief-notice" role="alert">
          <Text>{retryError}</Text>
        </p>
      ) : null}
      <div className={updating ? 'wb-brief-body is-stale' : 'wb-brief-body'}>
        <p className="wb-brief-headline">
          <Text>{headline}</Text>
          {working ? <span className="wb-writing"> 正在生成…</span> : null}
        </p>
        {recent > 0 ? (
          <a className="wb-link wb-recent" href={recentDoneHref(ws)}>
            最近完成 {recent} 项 ↓
          </a>
        ) : null}
        {decisionBlock(ws, lead)}
      </div>
      <footer className="wb-brief-foot">
        <span className="wb-brief-time">{timeLabel}</span>
        <span className="wb-brief-more">
          <span className="wb-sep" aria-hidden="true"> · </span>
          <button
            type="button"
            className="wb-link"
            aria-expanded={expanded}
            onClick={toggleExpanded}
          >
            {expanded ? '收起 ▾' : '展开 ▸'}
          </button>
        </span>
        {modelCredit ? (
          <>
            <span className="wb-sep" aria-hidden="true"> · </span>
            {modelCredit}
          </>
        ) : null}
        <span className="wb-sep" aria-hidden="true"> · </span>
        <ModelPicker
          triggerLabel="更换模型"
          currentName={r.model ?? null}
          triggerClassName="wb-link"
          disabled={offline}
        />
        {usage ? (
          <>
            <span className="wb-sep" aria-hidden="true"> · </span>
            <span className="wb-usage">{usage}</span>
          </>
        ) : null}
        {runningNotice ? (
          <>
            <span className="wb-sep" aria-hidden="true"> · </span>
            <span className="wb-running">
              <Text>{runningNotice}</Text>
            </span>
          </>
        ) : null}
      </footer>
    </section>
  );
}

/** 待你决定：只在有待决定的事项时出现。 */
export function decisionBlock(ws: string, lead: LeadData) {
  const items = decisionItems(lead);
  if (items.length === 0) return null;
  return (
    <section className="wb-decide" aria-label="待你决定" data-ws={ws}>
      <h3 className="wb-decide-title">待你决定</h3>
      <ul className="wb-decide-list">
        {items.map((text, i) => (
          <li key={`${i}-${text}`}>
            <Text>{text}</Text>
          </li>
        ))}
      </ul>
    </section>
  );
}
