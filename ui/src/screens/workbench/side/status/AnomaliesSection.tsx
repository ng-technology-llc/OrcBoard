import React, { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { acquireAnswerUndoGuard, releaseAnswerUndoGuard } from '../../../../api/version';
import type { Project } from '../../../../api/types';
import { makeRecord, postReply, readReceipt, withdrawItem } from '../../../../cards/ask/ask-send';
import { getLeadProblems, type ProblemItem } from '../../../../api/guards';
import {
  countProjectUnhandled,
  handledAnomaliesOf,
  unhandledAnomaliesOf,
} from '../../../../model/counts';
import type { AnomalyEntry } from '../../../../model/progress';
import { Text } from '../../../../parts/Text';
import { askOf, noticeOf } from './leadAsks';

interface AnomaliesSectionProps {
  project?: Project;
  isDisconnected?: boolean;
  /**
   * 无人处理的那几项标题后面接的东西（「工人和需求」面板传「无人处理」一词，#1642，#1548：标题黑字，只有记号和这个词是琥珀）；
   * 不给就是右栏原来的样子（整句琥珀）。由面板传进来，这几个字不进工作台首屏（#1298 的余量）。
   */
  unattendedTail?: React.ReactNode;
  /**
   * 旧用法：「转给领队」原来只把话填进发送框，填完由面板收起自己。现在一键发出（#1858），行上就地写结果，
   * 不再调用它；面板那边还在传，留着这个口子。
   */
  onFilled?: () => void;
}

/**
 * 一行「转给领队」之后的样子：
 * - sending：已经发出、撤回窗口还开着（发送中，可撤回）；
 * - sent：撤回窗口过了，话已送到领队；
 * - failed：没发出去，就地写原因，「转给领队」照旧能点。
 */
type AskState =
  | { phase: 'sending'; id: string }
  | { phase: 'sent' }
  | { phase: 'failed'; reason: string };

function reasonOf(err: unknown): string {
  return err instanceof Error && err.message ? err.message : '没有连上看板';
}

/**
 * 进度模型的一条（open 或 handling）→ 列表的一行。领队的问题沿用后台给的「转给领队」文字；
 * 其余（工人、工单、额度）用异常原文，工人的「转给领队」文字与旧列表相同。
 */
function problemOf(entry: AnomalyEntry, project: Project | undefined): ProblemItem {
  const hit = getLeadProblems(project?.lead, project).find((item) => item.text === entry.text);
  if (hit) return hit;
  if (entry.kind === 'worker') {
    return { text: entry.text, can_ask_lead: true, ask_text: `工人出现异常：${entry.text}，请处理。` };
  }
  return { text: entry.text };
}

/**
 * 每一行「转给领队」之后的样子按那条异常本身记（无人处理／有人处理 + 原文，同一句出现几次再按第几次分开），
 * 不按列表下标：看板刷新后前面的异常没了、列表挪了位置，「已通知领队」照旧跟着那一条，不落到别的行上。
 */
function rowKeysOf(list: ProblemItem[], group: 'open' | 'handled'): string[] {
  const seen = new Map<string, number>();
  return list.map((prob) => {
    const n = seen.get(prob.text) ?? 0;
    seen.set(prob.text, n + 1);
    return `${group}:${n}:${prob.text}`;
  });
}

// 「异常自动转交领队」只在页头「设置 ▾」里放一份（D-4b），这一块不再放开关。
export const AnomaliesSection: React.FC<AnomaliesSectionProps> = ({
  project,
  isDisconnected = false,
  unattendedTail,
}) => {
  // 标题、列表、左栏同一份（model/counts 的 unhandledAnomaliesOf，#1492）：列表的条数就是「N 处异常」的 N
  const problems: ProblemItem[] = unhandledAnomaliesOf(project).map((entry) => problemOf(entry, project));
  // 有人处理的（已自动通知领队）不计入无人处理，折起来放在列表下面（ux-design-v3 §5.2：有人处理的折起）
  const handled: ProblemItem[] = handledAnomaliesOf(project).map((entry) => problemOf(entry, project));

  const [asked, setAsked] = useState<Record<string, AskState>>({});
  const [withdrawing, setWithdrawing] = useState(0);
  const [showHandled, setShowHandled] = useState<boolean>(false);
  // 每一行在路上的发话请求（撤回时后台若还没收到，等它有了结果再撤一次）和撤回窗口的计时器
  const inflight = useRef<Record<string, Promise<void>>>({});
  const timers = useRef<Record<string, ReturnType<typeof setTimeout>>>({});
  const guardKey = `anomaly:${useId()}`;
  const hasUndoWindow = Object.values(asked).some((s) => s.phase === 'sending') || withdrawing > 0;

  useLayoutEffect(() => {
    if (!hasUndoWindow) return;
    acquireAnswerUndoGuard(guardKey);
    return () => releaseAnswerUndoGuard(guardKey);
  }, [hasUndoWindow, guardKey]);

  useEffect(() => {
    const own = timers.current;
    return () => {
      Object.values(own).forEach((t) => clearTimeout(t));
    };
  }, []);

  if (problems.length === 0) {
    return null;
  }

  const pane = project?.lead?.pane ?? '';

  const setRow = (key: string, next: AskState | null) => {
    setAsked((prev) => {
      const copy = { ...prev };
      if (next) copy[key] = next;
      else delete copy[key];
      return copy;
    });
  };

  // 只在这一行还是同一次发话时改它：撤回或重发以后，旧请求晚到的结果不覆盖新的样子
  const updateIfSame = (key: string, id: string, next: AskState | null) => {
    setAsked((prev) => {
      const cur = prev[key];
      if (!cur || cur.phase !== 'sending' || cur.id !== id) return prev;
      const copy = { ...prev };
      if (next) copy[key] = next;
      else delete copy[key];
      return copy;
    });
  };

  // 「转给领队」一键发出（同「催领队确认」：/api/reply 带页面生成的编号，撤回按同一个编号认），
  // 行上原位写「已通知领队 · 发送中 · 撤回」；撤回窗口过了只留「已通知领队」；发送失败就地写原因（ux-design-v3 2.1、M3、M4）
  // idx 只进发话编号（编号另带时刻，不会重）；行上的样子按 key 记
  const handleAskLead = (key: string, idx: number, prob: ProblemItem) => {
    if (isDisconnected) return;
    const text = prob.ask_text ?? askOf(prob.text).text;
    if (!text) return;
    if (!pane) {
      setRow(key, { phase: 'failed', reason: '这位领队的窗口已经不在' });
      return;
    }
    clearTimeout(timers.current[key]);
    const rec = makeRecord('nudge', `anomaly:${pane}:${idx}`, { label: '转给领队' }, Date.now());
    setRow(key, { phase: 'sending', id: rec.itemId });
    const call = postReply({ pane, text, item_id: rec.itemId });
    inflight.current[key] = call.then(
      () => undefined,
      () => undefined,
    );
    call.then(
      (res) => {
        const deadline = readReceipt(res).deadline ?? rec.deadline;
        timers.current[key] = setTimeout(
          () => updateIfSame(key, rec.itemId, { phase: 'sent' }),
          Math.max(0, deadline - Date.now()),
        );
      },
      (err: unknown) => updateIfSame(key, rec.itemId, { phase: 'failed', reason: reasonOf(err) }),
    );
  };

  // 撤回：按发出那一条的编号撤；撤回后这一行回到「转给领队」（ux-design-v3 3.4），撤不回说明话已经送到
  const handleWithdraw = (key: string, id: string) => {
    clearTimeout(timers.current[key]);
    setRow(key, null);
    setWithdrawing((n) => n + 1);
    withdrawItem({ pane, id }, inflight.current[key] ?? null)
      .then(
        () => undefined,
        () => setRow(key, { phase: 'sent' }),
      )
      .finally(() => setWithdrawing((n) => Math.max(0, n - 1)));
  };

  // 无人处理的：▲ 琥珀，项的字也是琥珀（#1494）；有人处理的（领队已经在管）：○ 灰，字是正文色（状态图例）
  const renderRows = (list: ProblemItem[], isHandled = false): React.JSX.Element[] => {
    const keys = rowKeysOf(list, isHandled ? 'handled' : 'open');
    return list.map((prob, i) => {
      const key = keys[i] ?? String(i);
      // 发话编号里的序号：有人处理的从 1000 起，免得和无人处理的撞上
      const idx = (isHandled ? 1000 : 0) + i;
      // 后台只给异常的一句话：能不能转给领队、提示怎么写、旁边的自动通知小字，都由这句话和 health.auto_notify 算出
      const ask = prob.can_ask_lead === true ? { text: prob.ask_text ?? null, hint: null } : askOf(prob.text);
      const noticeText = noticeOf(prob.text, project?.lead?.health?.auto_notify);
      const state = asked[key];

      return (
        <li key={key}>
          <div className={isHandled ? 'ls-t' : 'ls-t lp-anom-title'}>
            <span className="status-mark" data-tone={isHandled ? 'gray' : 'amber'}>
              {isHandled ? '○' : '▲'}
            </span>
            <Text>{prob.text}</Text>
            {isHandled ? null : unattendedTail}
          </div>

          {noticeText && (
            <div className="ls-sub">
              <Text>{noticeText}</Text>
            </div>
          )}

          {state?.phase === 'sending' ? (
            <div className="ls-sub" style={{ marginTop: '4px' }}>
              {'已通知领队 · 发送中 · '}
              <button type="button" className="lp-anom-ask-btn" onClick={() => handleWithdraw(key, state.id)}>
                撤回
              </button>
            </div>
          ) : state?.phase === 'sent' ? (
            <div className="ls-sub" style={{ marginTop: '4px' }}>
              已通知领队
            </div>
          ) : ask.text === null ? (
            ask.hint ? (
              <div className="ls-sub" style={{ marginTop: '4px' }}>
                <Text>{ask.hint}</Text>
              </div>
            ) : null
          ) : (
            <div>
              {state?.phase === 'failed' ? (
                <div className="ls-sub" role="alert" style={{ marginTop: '4px' }}>
                  <Text>{`▲ 未送达：${state.reason}`}</Text>
                </div>
              ) : null}
              <button
                type="button"
                className="lp-anom-ask-btn"
                onClick={() => handleAskLead(key, idx, prob)}
                disabled={isDisconnected}
              >
                转给领队
              </button>
            </div>
          )}
        </li>
      );
    });
  };

  return (
    <section
      id="lp-anoms"
      className="lp-anoms"
      data-lead-block="anomalies"
      aria-label="异常"
      tabIndex={-1}
    >
      {/* 标题只说一遍「异常」：「▲ N 处异常」，照首页同类行的写法（#1762）；区域名仍叫「异常」 */}
      <div className="ls-reg-h">
        <h2>
          <span className="status-mark" data-tone="amber">
            ▲
          </span>
          {`${countProjectUnhandled(project)} 处异常`}
        </h2>
      </div>

      <ul className="lp-health-problems ls-items">{renderRows(problems)}</ul>

      {handled.length > 0 ? (
        <div className="lp-anoms-handled">
          <button
            type="button"
            className="lp-anoms-handled-btn"
            aria-expanded={showHandled}
            onClick={() => setShowHandled((v) => !v)}
          >
            <span className="fold-label">{`有人处理的 ${handled.length} 处`}</span>{' '}
            <span className="fold-arrow">{showHandled ? '▾' : '▸'}</span>
          </button>
          {showHandled ? <ul className="lp-health-problems ls-items">{renderRows(handled, true)}</ul> : null}
        </div>
      ) : null}
    </section>
  );
};
