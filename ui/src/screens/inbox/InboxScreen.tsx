/**
 * 待你决定页面组件（负责单：S27a、S27b，地址 `#inbox`）
 *
 * 规范：照 docs/design/inbox.md：
 * - 集中排队呈现各项目待定事项（答题卡、待你操作卡）；
 * - 窄于 1024 一栏（焦点卡在上、其余清单在下），≥1024 清单加详情两栏，再宽也不加栏（#1651）；
 * - 不变式：画面不引用别的画面、不直接引用 Radix；只经 model/counts.ts 取数；
 *   没有类型断言（as const 除外）。文件不超过 400 行。
 */

import React, { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import { useBoard } from '../../api/board';
import { useWidth } from '../../ui/useWidth';
import { PageHead } from '../../ui/PageHead';
import { countsOf } from '../../model/counts';
import { countBoardTodo } from '../../model/asks';
import { Card } from '../../cards/registry';
import { HeldCard } from '../../cards/ask/HeldCard';
import { Text } from '../../parts/Text';
import { AnsweredSection } from '../../parts/answered/AnsweredSection';
import { getInboxLayoutMode } from './inboxLayout';
import { useHandledStore } from '../../parts/handled/handled';
import {
  handledSig,
  extractInboxQuestions,
  extractInboxActions,
  openInboxActions,
  extractInboxGlances,
  extractInboxShelved,
  extractInboxAnsweredAndDismissed,
  formatInboxSubtitle,
  resolveFocusedKey,
  type InboxItem,
} from './inboxModel';
import { InboxSource } from './InboxSource';
import { InboxRestList, restHeading } from './InboxRestList';
import { InboxFold } from './InboxFold';
import './inbox.css';

function parseHashTarget(hash: string): string | null {
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  const pathPart = raw.split('?')[0] || '';
  const segs = pathPart.split('/').filter(Boolean);
  if (segs[0] === 'inbox' && segs[1]) {
    try {
      return decodeURIComponent(segs[1]);
    } catch {
      return segs[1];
    }
  }
  const qIndex = raw.indexOf('?');
  if (qIndex >= 0) {
    const sp = new URLSearchParams(raw.slice(qIndex + 1));
    const p = sp.get('p') || sp.get('ws') || sp.get('item');
    if (p) return p;
    const focus = sp.get('focus') || sp.get('detail');
    if (focus) {
      return focus.startsWith('task:') ? focus.slice(5) : focus;
    }
  }
  return null;
}

/** 这个项目领队的对话（「查看对话 ›」「打开完整对话 ›」、待查看的行都去这里） */
function leadHref(projectId: string): string {
  return `#leads/${encodeURIComponent(projectId)}`;
}

export function InboxScreen(): React.JSX.Element {
  const { data: boardData, isDisconnected, refetch } = useBoard();
  // 只在连续失败到「断线」时才算离线：一次轮询超时不该把按钮灰掉，点了没反应（#1425）
  const offline = isDisconnected;
  const widthState = useWidth();
  const layout = getInboxLayoutMode(widthState.width);

  const { handled, markHandled, undoHandled } = useHandledStore();
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const lastScrolledKeyRef = useRef<string | null>(null);
  const prevItemKeysRef = useRef<string[]>([]);
  const prevActiveKeyRef = useRef<string | null>(null);

  const counts = useMemo(() => countsOf(boardData), [boardData]);
  // 焦点卡那一项：它被选了不回答，照旧留在原位（#1768），换到别的项才离开
  const [keepKey, setKeepKey] = useState<string | null>(null);
  const questions = useMemo(() => extractInboxQuestions(boardData, undefined, keepKey), [boardData, keepKey]);
  const actions = useMemo(() => extractInboxActions(boardData, handled), [boardData, handled]);
  // 还没点「已处理」的待办：页头、详情底部、列表三处都数它（#2089）
  const openActions = useMemo(() => openInboxActions(actions), [actions]);

  // 看板上已经没有的事项，它的「已处理」记录一并清掉（看板还没来时不清）
  useEffect(() => {
    if (!boardData) return;
    const present = new Set(actions.map((a) => a.key));
    for (const key of handled.keys()) if (!present.has(key)) undoHandled(key);
  }, [boardData, actions, handled, undoHandled]);

  const allItems: InboxItem[] = useMemo(() => [...questions, ...actions], [questions, actions]);
  const activeProjectIds = useMemo(
    () => new Set([
      ...questions.filter((q) => !q.dismissed).map((q) => q.projectId),
      ...openActions.map((a) => a.projectId),
    ]),
    [questions, openActions],
  );

  const glances = useMemo(() => extractInboxGlances(boardData, activeProjectIds), [boardData, activeProjectIds]);
  const shelvedCount = useMemo(() => extractInboxShelved(boardData), [boardData]);
  const { answered, dismissed } = useMemo(() => extractInboxAnsweredAndDismissed(boardData), [boardData]);

  // B-inbox-9002: 映射 ?focus=task:<id> 为 ?detail=task:<id>（详情侧栏接口约定）
  useEffect(() => {
    const raw = typeof window !== 'undefined' ? window.location.hash : '';
    if (raw.includes('focus=task:')) {
      const replaced = raw.replace(/focus=(task:[^&]+)/, 'detail=$1');
      if (replaced !== raw) {
        window.location.hash = replaced;
      }
    }
  }, []);

  // 同步路由目标与选中项
  const hashTarget = typeof window !== 'undefined' ? parseHashTarget(window.location.hash) : null;
  const currentKey = useMemo(
    () => resolveFocusedKey(allItems, hashTarget, selectedKey),
    [allItems, hashTarget, selectedKey],
  );

  const focusedItem = useMemo(
    () => allItems.find((it) => it.key === currentKey) || allItems[0] || null,
    [allItems, currentKey],
  );
  useEffect(() => setKeepKey(focusedItem?.key ?? null), [focusedItem?.key]);

  // B-inbox-9504: 回答完成后自动将选中状态与输入焦点移至下一张卡片
  useEffect(() => {
    const prevKeys = prevItemKeysRef.current;
    const currentKeys = allItems.map((it) => it.key);
    prevItemKeysRef.current = currentKeys;

    const prevActive = prevActiveKeyRef.current;
    prevActiveKeyRef.current = currentKey;

    if (prevActive && prevKeys.length > 0 && prevKeys.includes(prevActive) && !currentKeys.includes(prevActive)) {
      const oldIdx = prevKeys.indexOf(prevActive);
      const nextKey = currentKeys[oldIdx] || currentKeys[oldIdx - 1] || currentKeys[0] || null;
      if (nextKey) {
        setSelectedKey(nextKey);
        window.location.hash = `#inbox/${encodeURIComponent(nextKey)}`;
      }
      const focusInteractive = () => {
        const focusCard = rootRef.current?.querySelector('[data-inbox-focus]') || document.querySelector('[data-inbox-focus]');
        const target = focusCard?.querySelector('button.ask-opt, textarea, input, button:not([disabled]), [tabindex="0"]');
        if (target instanceof HTMLElement) {
          target.focus();
        }
      };
      focusInteractive();
      requestAnimationFrame(focusInteractive);
    }
  }, [allItems, currentKey]);

  // B-inbox-018: 定位完成后后续数据轮询不再把页面强行拉回
  // 窄屏的焦点卡总排在组标题正下方：对组标题做 nearest，而不是对卡（#2454）。卡比一屏高时对卡做 nearest
  // 会把卡顶对到页头底、组标题被推到页头下面；对组标题做，默认打开时它本来就在视野里、不滚，
  // 点名或从下面清单点了一行时回到顶上，组标题和卡一起露出来。宽屏照旧对卡。
  // 窄屏地址没点名（默认第一项）时不为对焦而滚：组标题本来就在顶上；整页刷新后外壳已恢复出滚动位置，
  // 这时对组标题做 nearest 会把读到一半的页面拉回开头（router.md「刷新整页后恢复滚动距离」）。
  const isNarrow = widthState.isNarrow;
  const named = hashTarget !== null;
  useEffect(() => {
    if (!focusedItem || lastScrolledKeyRef.current === focusedItem.key) return;
    if (isNarrow && !named) return;
    lastScrolledKeyRef.current = focusedItem.key;
    const key = focusedItem.key;
    requestAnimationFrame(() => {
      try {
        const el = document.querySelector(`[data-inbox-focus="${CSS.escape(key)}"]`);
        // 这一帧到之前已经点进这张卡的框、键盘也弹起了：卡的位置由答题卡的 keepAboveKeyboard 对好（贴住附件栏），
        // 再 scrollIntoView 会把滚动位置拉回去，卡被推到附件栏下面（#1720）
        const keyboardUp = document.documentElement.classList.contains('kb-bench');
        if (keyboardUp && el?.contains(document.activeElement)) return;
        const title = isNarrow ? rootRef.current?.querySelector('[data-inbox-group-title]') : null;
        (title ?? el)?.scrollIntoView({ block: 'nearest' });
      } catch {
        // CSS.escape 兜底
      }
    });
  }, [focusedItem, isNarrow, named]);

  // 地址里点名了一项（左栏「待办」、行、直接打开 #inbox/<项>）：那张卡取得焦点，同一项只做一次（#1508）。
  // 没有点名时（默认第一项）不抢焦点。
  const lastFocusedKeyRef = useRef<string | null>(null);
  useEffect(() => {
    if (!focusedItem || !hashTarget || lastFocusedKeyRef.current === focusedItem.key) return;
    lastFocusedKeyRef.current = focusedItem.key;
    const key = focusedItem.key;
    requestAnimationFrame(() => {
      try {
        const card = document.querySelector<HTMLElement>(`[data-inbox-focus="${CSS.escape(key)}"]`);
        const target = card?.querySelector<HTMLElement>('button:not([disabled]), textarea, input, [tabindex="0"]');
        // 窄屏位置由上面那次滚动定好；focus() 自己再滚会把卡里第一个按钮拉进视野、组标题又被推到页头下面（#2454）
        target?.focus(isNarrow ? { preventScroll: true } : undefined);
      } catch {
        // CSS.escape 不可用时不抢焦点
      }
    });
  }, [focusedItem, hashTarget, isNarrow]);

  const selectItem = useCallback((key: string) => {
    setSelectedKey(key);
    window.location.hash = `#inbox/${encodeURIComponent(key)}`;
  }, []);

  const handleMarkHandled = markHandled;
  const handleUndoHandled = undoHandled;

  const handleViewLead = useCallback((projectId: string) => {
    window.location.hash = leadHref(projectId);
  }, []);

  // 已处理的事不再算「待操作」（#1425）；数和详情底部、列表同一个函数（#2089）。
  // 待查看的数也用列出的行数（#1533），副标题与下面的段落不会一个说有、一个说没有
  const subtitle = formatInboxSubtitle({ ...counts, action: openActions.length, glance: glances.length });
  // 「其余 N 项」的 N 就是这里的行数，不另算（与 countsOf 的 decide 对得上，见 inbox-sample.test.tsx）
  const restItems = useMemo(
    () => (focusedItem ? allItems.filter((it) => it.key !== focusedItem.key) : []),
    [allItems, focusedItem],
  );
  // 留在原位的不回答那张卡不算待你回答，不进清单行
  const openItems = useMemo(() => allItems.filter((it) => !(it.kind === 'question' && it.dismissed)), [allItems]);

  // 一栏：卡在上，卡下「其余 N 个问题」（不含选中项）；两栏：左列清单列全部事项、选中行高亮，右列详情
  const twoCol = layout === '2-col';
  const hasTail = answered.length > 0 || dismissed.length > 0 || glances.length > 0 || shelvedCount > 0;
  // 手机没有「其余」那块（清单没有行）时末尾几行进焦点卡（#2395）；宽屏照旧在左列清单下面
  const tailInCard = !twoCol && hasTail && focusedItem !== null && restItems.length === 0;

  const renderFocusCard = () => {
    if (!focusedItem) return null;
    // 「第 i 项待办，共 M 项」：i 是这一项在未处理的待办里排第几，M 是未处理的总数，和页头同一个数（#2089）
    const actionIndex = focusedItem.kind === 'action' ? openActions.findIndex((a) => a.key === focusedItem.key) : -1;
    const actionPosition = actionIndex >= 0 ? { index: actionIndex + 1, total: openActions.length } : undefined;
    return (
      <section
        className="ib-focus global-answer" data-kb-drop-host=""
        data-inbox-focus={focusedItem.key}
      >
        {/* 一张白卡（#1651，和首页焦点卡同一外框 #1649）；答题卡整体的新样子归 #1637。
            卡底「查看对话 ›」，下面是「领队简报 ▸」「领队最近一条 ▸」两个折叠入口（#1652，原来的简报和出处栏收进来） */}
        <div className="ib-focus__card">
          {focusedItem.kind === 'question' ? (
            <Card
              key={focusedItem.key}
              kind="ask"
              ask={focusedItem.ask}
              dialog={focusedItem.dialog}
              pane={focusedItem.pane}
              projectName={focusedItem.projectName}
              order={focusedItem.order}
              offline={offline}
              chatHref={leadHref(focusedItem.projectId)}
            />
          ) : focusedItem.held ? (
            <HeldCard
              key={focusedItem.key}
              held={focusedItem.held}
              projectName={focusedItem.projectName}
              offline={offline}
              onDone={() => void refetch()}
            />
          ) : (
            <Card
              key={focusedItem.key}
              kind="action"
              title={focusedItem.title}
              project={focusedItem.projectName}
              since={focusedItem.since}
              now={focusedItem.now}
              next={focusedItem.next}
              position={actionPosition}
              handledAt={focusedItem.handledAt}
              offline={offline}
              onHandled={() => handleMarkHandled(focusedItem.key, handledSig(focusedItem.title, focusedItem.now))}
              onUndo={() => handleUndoHandled(focusedItem.key)}
              onView={() => handleViewLead(focusedItem.projectId)}
            />
          )}
          {/* 待办卡自己有「查看对话 ›」按钮、答题卡写在卡底；没送到的话那张卡没有，补在这里 */}
          {focusedItem.kind === 'action' && focusedItem.held ? (
            <a className="ib-chat-link" href={leadHref(focusedItem.projectId)}>查看对话 ›</a>
          ) : null}
          <div className="ib-card-folds">
            {focusedItem.brief ? (
              <InboxFold id="brief" title="领队简报">
                <div className="ib-card-brief" data-testid="inbox-brief">
                  <Text>{focusedItem.brief}</Text>
                </div>
              </InboxFold>
            ) : null}
            <InboxFold id="source" title="领队最近一条">
              <InboxSource
                projectId={focusedItem.projectId}
                projectName={focusedItem.projectName}
                lead={focusedItem.lead}
                onOpenConversation={handleViewLead}
              />
            </InboxFold>
          </div>
          {/* 手机没有「其余」那块时，末尾几行并成焦点卡的最后几行，不另起无标题白块（#2395，同首页 #2348） */}
          {tailInCard ? renderTail('ib-tail ib-tail--in-card') : null}
        </div>
      </section>
    );
  };

  // 清单末尾的两行折起（#1652）：「◆ 待查看 N ▸」点开是普通清单行（第一行项目名、第二行领队的话，#1544），
  // 「– 搁置 N 项 ▸」点开是那句说明
  const renderGlance = () => {
    // 标题的数只数下面列出的行（#1533）：countsOf 的 glance 把已在待你决定里的项目也算进来，那些不列，数就对不上
    if (glances.length === 0) return null;
    return (
      <InboxFold
        id="glance"
        mark="◆"
        title="待查看"
        count={String(glances.length)}
        countClassName="ib-glance-count"
        className="ib-glance"
        wrapProps={{ 'data-inbox-glance': '' }}
      >
        <p className="ib-glance-sub">领队已回复，无需回答</p>
        <ul className="ib-glance-list group">
          {glances.map((g) => (
            <li
              key={g.key}
              className="ib-glance-row group-row"
              role="button"
              tabIndex={0}
              onClick={() => handleViewLead(g.projectId)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  handleViewLead(g.projectId);
                }
              }}
            >
              <span className="ib-glance-main group-row__main">
                <span className="ib-glance-proj"><Text>{g.projectName}</Text></span>
                <span className="ib-glance-what"><Text>{g.said}</Text></span>
              </span>
              <span className="group-row__end" aria-hidden="true">›</span>
            </li>
          ))}
        </ul>
      </InboxFold>
    );
  };

  const renderShelf = () => {
    if (shelvedCount === 0) return null;
    return (
      <InboxFold id="shelf" mark="–" title="搁置" count={`${shelvedCount} 项`}>
        <p className="ib-shelf">超过 12 小时未处理，不计入待你决定</p>
      </InboxFold>
    );
  };

  const renderHandled = () => {
    if (answered.length === 0 && dismissed.length === 0) return null;
    return (
      <AnsweredSection
        answered={answered}
        dismissed={dismissed}
        screenId="inbox"
        offline={offline}
      />
    );
  };

  const renderTail = (className: string) => (
    <div className={className} data-inbox-tail>
      {renderHandled()}
      {renderGlance()}
      {renderShelf()}
    </div>
  );

  const listItems = twoCol ? openItems : restItems;
  // 手机组标题「待你决定 N」：待你回答的题数加未处理待操作数，与底部导航徽标、首页共用同一算法（#2396）；都没事时只写「待你决定」
  const narrowCount = useMemo(() => countBoardTodo(boardData, handled), [boardData, handled]);
  const narrowTitle = narrowCount > 0 ? `待你决定 ${narrowCount}` : '待你决定';
  const restTitle = twoCol ? null : restHeading(restItems);

  return (
    <div ref={rootRef} className="ib-page" data-inbox-layout={layout}>
      {/* 页头和两栏是兄弟：宽屏是这一页自己的页头（页名在 h1，副标题在下面一行）；
          窄屏页名只在顶栏，小结并进焦点卡上方的组标题（#2349），不再画 .ib-head / inbox-sub */}
      {widthState.isNarrow ? (
        <h2 className="ib-focus-h group-title" data-inbox-group-title>{narrowTitle}</h2>
      ) : (
        <PageHead
          className="ib-head"
          title="待你决定"
          sub={<p className="ib-sub" data-testid="inbox-sub">{subtitle}</p>}
          align="start"
        />
      )}

      {/* 一栏和两栏共用同一棵树，只靠样式换排法：跨 1024 时卡片里的输入框不重建（#1199、#1651）。
          详情列在前（读屏、Tab 先到卡）；一栏时两列拆开成一串 */}
      <div className={twoCol ? 'ib-columns ib-columns--2' : 'ib-columns ib-columns--1'}>
        <section className="ib-col ib-col-detail" data-col="detail" aria-label="详情">
          {renderFocusCard()}
        </section>
        <div className="ib-col ib-col-list" data-col="list">
          {restTitle ? <h2 className="ib-rest-h group-title">{restTitle}</h2> : null}
          <div className={twoCol ? 'ib-list-group' : 'ib-list-group group'}>
            <InboxRestList
              items={listItems}
              onPick={selectItem}
              listLabel={restTitle ?? undefined}
              currentKey={twoCol ? focusedItem?.key ?? null : null}
              onUndo={handleUndoHandled}
            />
            {/* 宽屏照旧总是渲染 .ib-tail 以保留原有下边距，窄屏无末尾行或末尾行已进焦点卡时省掉以便 .ib-list-group:empty 收起 */}
            {twoCol || (hasTail && !tailInCard) ? renderTail('ib-tail') : null}
          </div>
        </div>
      </div>
    </div>
  );
}

export default InboxScreen;
