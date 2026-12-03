import React from 'react';
import type { Project } from '../../../../api/types';
import { requests } from '../../../../model/progress';
import { FollowUp } from '../requests/FollowUp';
import { readAsk } from '../../../../cards/ask/ask-model';
import { Text } from '../../../../parts/Text';

type LeadAsk = NonNullable<NonNullable<NonNullable<Project['lead']>['report']>['asks']>[number]; // copy-ok: 接口字段名

interface YouSectionProps {
  project?: Project;
  isDisconnected?: boolean;
  /**
   * 点一道待答题时做什么（「工人和需求」面板：回到提醒条那张卡，#1642）；
   * 不给就是右栏原来的做法：焦点放进发送框。
   */
  onPickAsk?: (ask: LeadAsk) => void;
}

/**
 * 一道待答题在摘要里的样子，照答题卡本体分行（#1302，N-2）：标题、问句、选项各占一行。
 * 后台给的 question 是「标题 / 问句 / - A. … / - B. …」连成的一段，拆法和卡本体同一个（readAsk），
 * 读不出来（题面是空的）就退回原来整段一行。
 */
function AskLines({ ask }: { ask: { question?: string | null } }): React.JSX.Element {
  const view = readAsk(ask);
  if (!view) {
    return (
      <div className="ls-t">
        <Text>{ask.question}</Text>
      </div>
    );
  }
  // 题面里还留着的「- A. …」选项行：卡本体把它画成一条条列表项，这里去掉行首的「- 」，一行一条。
  const bodyLines = view.body
    .split('\n')
    .map((line) => line.trim().replace(/^[-*]\s+/, ''))
    .filter((line) => line !== '');
  // 选项行已经被拆出题面的（后台的选项回复和题面里那一行对得上），选项带着那一行的字，补回来；
  // 没拆出的选项行还在上面的题面里，不再重复列一遍，也不写卡上没有的回复文字。
  const optionLines = view.options.filter((option) => option.description).map((option) => `${option.label}. ${option.description}`);
  return (
    <>
      <div className="ls-t">
        <Text>{view.title}</Text>
      </div>
      {[...bodyLines, ...optionLines].map((line, at) => (
        <div className="ls-sub" key={`line-${at}`}>
          <Text>{line}</Text>
        </div>
      ))}
    </>
  );
}

/** 题目：和卡头同一个读法（readAsk 的标题）；读不出来就用整段题面 */
function askTitle(ask: { question?: string | null }): string {
  return readAsk(ask)?.title ?? String(ask.question ?? '').trim();
}

export const YouSection: React.FC<YouSectionProps> = ({ project, isDisconnected = false, onPickAsk }) => {
  const lead = project?.lead;
  const asks = lead?.report?.asks || [];
  // 选了不回答的文件题照旧在 asks 里、带 dismissed（#1768）：不算待你回答，列在下面「不回答」那段
  // 已答待确认的题后台写在 awaiting_confirm 上（answered 恒为 false）：不算待你回答，列在「已回答，待领队确认」（#1770）
  const isAnswered = (a: LeadAsk): boolean => Boolean(a.answered) || a.awaiting_confirm === true;
  const unansweredAsks = asks.filter((a) => !isAnswered(a) && !a.cleared && !a.dismissed);
  const answeredAsks = asks.filter((a) => isAnswered(a) && !a.dismissed);
  const dismissedInAsks = asks
    .filter((a) => a.dismissed === true)
    .map((a) => String(a.question || '').trim())
    .filter((question) => question !== '');
  // 对话里猜出的题选了「跳过（领队定）」：后台把它从 asks 里清掉，只在 recently_cleared 里留一条（reason dismissed）。
  // 同一题「不回答」之后又「恢复」再「不回答」会留下多条，按题面只取最新一条（recently_cleared 是倒序的）。
  // 领队又把题问回来时，recently_cleared 里那条还在，这里按题面去重，不再列成不回答。
  const openQuestions = new Set(asks.filter((a) => !a.dismissed).map((a) => String(a.question || '').trim()));
  const seenDismissed = new Set<string>(dismissedInAsks);
  const clearedDismissed = (lead?.recently_cleared ?? [])
    .filter((item) => {
      const question = item.question.trim();
      if (item.reason !== 'dismissed' || question === '') return false;
      if (openQuestions.has(question) || seenDismissed.has(question)) return false;
      seenDismissed.add(question);
      return true;
    })
    .map((item) => item.question.trim());
  const dismissedAsks = [...dismissedInAsks, ...clearedDismissed].map((question) => ({ question }));

  // 待你操作的事：和「你交代的事」用同一份 requests(project)，每一项只在这里列一次（#1421）。
  // 待领队确认的需求不在这里（#1509）：它们折在「其余折起」的一行里，点开才列。
  const requestSegments = requests(project).segments;
  const mineRequests = requestSegments.mine;
  const pane = project?.lead?.pane ?? null;

  const hasItems =
    unansweredAsks.length > 0 ||
    answeredAsks.length > 0 ||
    dismissedAsks.length > 0 ||
    mineRequests.length > 0;

  if (!hasItems) {
    return null;
  }

  const handleFocusCompose = () => {
    if (isDisconnected) return;
    const el =
      document.getElementById('lead-compose') || document.querySelector('.lp-reminder-card');
    if (el instanceof HTMLElement) {
      el.focus();
    }
  };

  return (
    <section className="lp-you-blk" data-lead-block="you" aria-label="待办">
      <div className="ls-reg-h">
        <h2>待办</h2>
      </div>

      {unansweredAsks.length > 0 && (
        <div className="lp-you-asks-group">
          <div className="ls-seg-h">
            <h3>
              <span className="status-mark you" data-tone="red">
                ●
              </span>
              待你回答 {unansweredAsks.length} 个问题
            </h3>
          </div>
          <ul className="ls-items">
            {unansweredAsks.map((ask, idx) => (
              <li key={ask.card_key || ask.ask_id || `ask-${idx}`}>
                <button
                  type="button"
                  className="lp-you-ask"
                  onClick={onPickAsk ? () => onPickAsk(ask) : handleFocusCompose}
                  disabled={isDisconnected}
                >
                  <AskLines ask={ask} />
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}

      {answeredAsks.length > 0 && (
        <div className="lp-you-answered-group">
          <ul className="ls-items">
            {answeredAsks.map((ask, idx) => {
              // 照卡头的写法「已回答，待领队确认 · 题目」（docs/design/lead-desk.md 问题文件一节）：答了几道就写几道各自的题目（#1818）
              const line = (
                <div className="ls-t">
                  <span className="status-mark" data-tone="gray">
                    ○
                  </span>
                  已回答，待领队确认 · <Text>{askTitle(ask)}</Text>
                </div>
              );
              return (
                <li key={ask.card_key || ask.ask_id || `ans-${idx}`}>
                  {onPickAsk ? (
                    <button type="button" className="lp-you-ask" onClick={() => onPickAsk(ask)} disabled={isDisconnected}>
                      {line}
                    </button>
                  ) : (
                    line
                  )}
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {dismissedAsks.length > 0 && (
        <div className="lp-you-dismissed-group">
          <ul className="ls-items">
            {dismissedAsks.map((item, idx) => (
              <li key={`${item.question}-${idx}`}>
                <div className="ls-t">
                  <span className="status-mark" data-tone="gray">
                    ○
                  </span>
                  不回答，已请领队定
                </div>
                <div className="ls-sub">
                  <Text>{item.question}</Text>
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}

      {mineRequests.length > 0 && (
        <div className="lp-you-mine-group">
          <div className="ls-seg-h">
            <h3>
              <span className="status-mark you" data-tone="red">
                ●
              </span>
              待办 {mineRequests.length} 项
            </h3>
          </div>
          <ul className="ls-items">
            {mineRequests.map((req) => (
              <li key={req.id} data-owner-request={req.id}>
                <div className="ls-t">
                  <Text>{req.title || '（没有标题）'}</Text>
                </div>
                <div className="ls-sub">
                  <Text>{req.now || '等待处理'}</Text>
                </div>
                <FollowUp itemId={req.id} itemTitle={req.title} pane={pane} offline={isDisconnected} />
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
};
