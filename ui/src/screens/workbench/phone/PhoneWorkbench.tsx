import { useState, useEffect, useLayoutEffect, useCallback, useMemo, useRef } from 'react';
import { useBoard } from '../../../api/board';
import type { Board, Project } from '../../../api/types';
import { countsOf } from '../../../model/counts';
import { useSoftKeyboardState } from '../../../ui/softKeyboardContext';
import { PhoneHeader, phonePanelAttention } from './PhoneHeader';
import { PhoneConversationView, PhoneDockRow } from './PhoneConversationView';
import { PhoneCompose } from './PhoneCompose';
import { Text } from '../../../parts/Text';
import { phoneCards } from './phoneCards';
import { LeadPanel } from '../panel/LeadPanel';
import type { PanelSegment } from '../panel/model';
import { useLeadSeenAt } from '../side/status/SinceSection';
import { addLocalSend } from '../conversation/timeline/sendStore';
import { deliverSend } from '../conversation/timeline/retry';
import { clearPaneQuote, quoteOf } from '../conversation/quote/store';
import { quotedBody } from '../conversation/quote/format';
import styles from './phone.module.css';

/** 工作区由工作台根从地址算好交进来（`#leads/<项目>` 和 `#workbench?ws=<项目>` 都认，#1641）；认不到就取第一个项目 */
function getActiveProject(board: Board | undefined, ws: string): Project | undefined {
  if (!board?.board?.projects?.length) return undefined;
  const found = ws ? board.board.projects.find((p) => p.id === ws) : undefined;
  return found ?? board.board.projects[0];
}

/**
 * 地址里带的面板段：`#leads/<ws>/workers` 打开到「工人」，`#leads/<ws>/asks` 打开到「需求」（原来两个页签的地址，#1644）；
 * 不带就是 null（只有对话，面板关着）
 */
function segmentFromHash(hash: string): PanelSegment | null {
  // 地址里带着详情（?detail=）时详情在最上面：面板先不开，详情关掉、地址回到 /workers 时再开到那一段
  if (hash.includes('detail=')) return null;
  if (hash.includes('/workers')) return 'workers';
  if (hash.includes('/asks')) return 'requests';
  return null;
}

/** 面板段在地址里的写法（原来两个页签的地址）；「领队」段没有 */
const SEGMENT_PATHS: Readonly<Partial<Record<PanelSegment, string>>> = { workers: 'workers', requests: 'asks' };

/**
 * 手机聊天页（#1644，样稿 A）：页头、对话、发送框；页头就是外壳顶栏（#1646：圆形返回、居中头像名字状态、右边圆按钮）。
 * 工人、需求、领队设置都收进页头右边「工人和需求」圆按钮打开的面板
 * （和宽屏同一份内容 panel/LeadPanel，窄于 1024 从底部升起）。
 * Esc 经 Layers：先离开输入框，再关面板；面板关掉后焦点回圆按钮，地址回到 `#leads/<ws>`。
 */
export function PhoneWorkbench({ ws }: { ws: string }) {
  const { data: board, isDisconnected } = useBoard();
  const { isKeyboardUp, isTouch } = useSoftKeyboardState();

  const [currentHash, setCurrentHash] = useState(() =>
    typeof window !== 'undefined' ? window.location.hash || '#leads' : '#leads',
  );

  useEffect(() => {
    const onHashChange = () => {
      setCurrentHash(window.location.hash || '#leads');
    };
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  const project = getActiveProject(board, ws);
  // 「新动态」的起点：在这一页上就算在看这位领队；离开这一页、换到别的领队、页面藏起来超过 5 分钟才记离开时刻。
  // 原来由「需求」页签里那一块记，页签收进面板后面板里那一份只读（#1642），改由这一页一直挂着记（同宽屏右栏）
  useLeadSeenAt(project?.id ?? '', project !== undefined);
  // 窗格：发送、草稿共用这一个（没有窗格的旧数据回退到「工单 id:lead」）；看板里没有项目时不拼窗格，发送框停用（#2471）
  const pane = project ? project.lead?.pane || `${project.id}:lead` : ''; // copy-ok: 窗格标识符
  const noProject = project === undefined;
  // 发送框停用照断线的写法（输入框、发送键、「＋」都停用）；看板取到了却没有项目时原因写在对话区（还在取看板时不写）
  const composeOff = isDisconnected || noProject;
  const showNoProject = noProject && board?.board !== undefined;

  // 「工人和需求」面板：地址带 /workers、/asks 时打开到那一段；点圆按钮时没有无人处理的异常但有看守程序或上下文提醒直达「领队」段，其余打开到「需求」段
  const hashSegment = segmentFromHash(currentHash);
  const [panelOpen, setPanelOpen] = useState(hashSegment !== null);
  const [segment, setSegment] = useState<PanelSegment>(hashSegment ?? 'requests');
  const panelButtonRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (hashSegment === null) return;
    setSegment(hashSegment);
    setPanelOpen(true);
  }, [hashSegment, currentHash]);

  const projectId = project?.id;
  const openPanel = useCallback(() => {
    const { targetSegment } = phonePanelAttention(project);
    setSegment(targetSegment);
    setPanelOpen(true);
    // 从 `#workbench?ws=` 进来的：打开到「需求」段时地址换成 `#leads/<项目>/asks`（和面板的段对上，#1641）；关面板回 `#leads/<项目>`。
    // 「领队」段没有自己的地址，打开到「领队」段时地址不动
    if (targetSegment === 'requests' && projectId && window.location.hash.startsWith('#workbench')) {
      window.location.hash = `#leads/${projectId}/asks`;
    }
  }, [project, projectId]);

  // 地址里带着段（/workers、/asks）时，面板里换段，地址跟着换（替换这一条，不多一条历史）：
  // 不跟的话从面板打开详情再关掉，地址回到旧的段，面板跟着跳回去（#1641）。「领队」段没有自己的地址，地址不动
  const onSegmentChange = useCallback(
    (next: PanelSegment) => {
      setSegment(next);
      const hash = window.location.hash;
      const path = SEGMENT_PATHS[next];
      if (!projectId || !path || segmentFromHash(hash) === null) return;
      const want = `#leads/${projectId}/${path}`;
      if (hash !== want) window.location.replace(want);
    },
    [projectId],
  );

  // 换到另一位领队（地址换成别的 #leads/<ws>）：和原来的页签一样回到对话，面板收起；地址带段的照地址开
  const shownProjectRef = useRef(projectId);
  useEffect(() => {
    if (shownProjectRef.current === projectId) return;
    shownProjectRef.current = projectId;
    if (segmentFromHash(window.location.hash) === null) setPanelOpen(false);
  }, [projectId]);

  const onPanelOpenChange = useCallback(
    (open: boolean) => {
      setPanelOpen(open);
      if (open) return;
      // 关面板：地址回到 #leads/<ws>（从 /workers、/asks 打开的也一样），焦点回圆按钮。
      // 焦点放在下一拍：面板自己先归还焦点；面板里「转给领队」这类动作随后再把焦点放到发送框，排在这之后
      const hash = window.location.hash;
      if (projectId && segmentFromHash(hash) !== null) window.location.hash = `#leads/${projectId}`;
      setTimeout(() => panelButtonRef.current?.focus(), 0);
    },
    [projectId],
  );

  // 发送走 1440 同一条发话链：本机记一条（时间线立刻显示），再 POST /api/reply；
  // 状态词、失败重试、与服务端记录对账都由那条链负责，页面这边不再自己拼一份。
  // 引用：有引用就按 1440 的格式接在话前面（「> 引用」空一行再接正文），发完引用清掉（同 compose 的 deliver）。
  const sendMessage = useCallback(
    (textToSend: string) => {
      const trimmed = textToSend.trim();
      if (!trimmed || isDisconnected || !pane) return;
      const quoted = quoteOf(pane)?.text ?? '';
      const text = quoted ? quotedBody(quoted, trimmed) : trimmed;
      if (quoted) clearPaneQuote(pane);
      const send = addLocalSend(pane, text);
      void deliverSend(send);
    },
    [isDisconnected, pane],
  );

  // 答题卡：待你回答的收在底部块第一行里，已结算的放进时间线按时刻显示（判据与 1440 同一份，见 phoneCards.ts）
  const projectName = project?.name || project?.label || project?.id || '';
  const cards = useMemo(
    () => (project?.lead ? phoneCards(project.lead) : { open: [], settled: [], asking: 0 }),
    [project?.lead],
  );
  // 待你回答的数：和 1440 的块同一处取数（countsOf 的 byProject[ws].asking），390 与 1440 才对得上
  const wsId = project?.id ?? '';
  const askingCount = wsId ? (countsOf(board).byProject[wsId]?.asking ?? cards.asking) : cards.asking;

  // 待答的卡默认收起（#2279，取代 #1302 D-4 的「默认展开」）：
  // 只显示一行提醒条，点提醒条才展开、再点收起；全部答完没有待答题时复位，之后再来待答题仍默认收起
  const [collapsed, setCollapsed] = useState(true);
  const [currentIndex, setCurrentIndex] = useState(0);
  const openCards = cards.open;
  // 待答的题变少（答完、换了项目）时把下标收回范围内
  useEffect(() => {
    if (currentIndex >= openCards.length && openCards.length > 0) setCurrentIndex(0);
  }, [currentIndex, openCards.length]);
  // 一道待答题都没有了：提醒条不见，复位回默认收起
  useEffect(() => {
    if (openCards.length === 0 && !collapsed) setCollapsed(true);
  }, [openCards.length, collapsed]);
  const expanded = openCards.length > 0 && !collapsed;

  const handleToggle = useCallback(() => setCollapsed((prev) => !prev), []);
  const handleStep = useCallback(
    (delta: number) => {
      setCurrentIndex((prev) => {
        const next = prev + delta;
        if (next < 0) return 0;
        if (next >= openCards.length) return Math.max(0, openCards.length - 1);
        return next;
      });
    },
    [openCards.length],
  );

  const benchRef = useRef<HTMLDivElement | null>(null);
  const dockRef = useRef<HTMLElement | null>(null);

  // 底部块固定在屏幕底（#2354）：量底部块实际高度写进 --dock-h，让对话区底部留白和 scroll-padding 跟着变；
  // 底部块长高（点开「待你回答」、多行输入、展开「领队等你定」）前本来停在底部时，重排后继续留在底部，不被新长高的块盖住
  useLayoutEffect(() => {
    const bench = benchRef.current;
    const dock = dockRef.current;
    if (!bench || !dock) return undefined;
    let lastH = -1;
    const sync = () => {
      const height = Math.round(dock.getBoundingClientRect().height * 100) / 100;
      if (height === lastH) return;
      lastH = height;
      const list = bench.querySelector<HTMLElement>('[data-testid="message-list"]');
      const active = document.activeElement;
      const editingCard = Boolean(list && active instanceof HTMLElement && list.contains(active) && active.closest('.ask-card'));
      const pinned = Boolean(list && !editingCard && list.scrollHeight - list.scrollTop - list.clientHeight <= 40);
      bench.style.setProperty('--dock-h', `${height}px`);
      if (list && pinned) list.scrollTop = list.scrollHeight;
    };
    sync();
    const ro = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(sync);
    ro?.observe(dock);
    return () => {
      ro?.disconnect();
      bench.style.removeProperty('--dock-h');
    };
  }, []);

  return (
    <div
      ref={benchRef}
      className={`lp-bench ${styles.bench}`}
      id="workbench-screen"
      data-testid="workbench-screen"
      data-ws={project?.id}
    >
      {/* 断线只由外壳顶上那一条横幅和心跳说，聊天页不再自画一份（#1648，#1554） */}

      {/* 页头：画进外壳的窄屏顶栏（只有一层，#1646），这里不占位置 */}
      <PhoneHeader project={project} panelOpen={panelOpen} onOpenPanel={openPanel} panelButtonRef={panelButtonRef} />

      {/* 页头以下、发送框以上：这一段是页面里唯一滚动的地方，发送框和导航不被内容盖住（#1372）。
          点开「待你回答」时卡在底部块里展开，这一段跟着变矮（#2352） */}
      <div className={styles.body} data-testid="phone-body">
        {/* 看板里没有项目：没有可发给的领队，写明发送框停用的原因 */}
        {showNoProject && (
          <Text as="p">
            看板里没有项目，无法发送。
          </Text>
        )}
        {/* 对话区：消息区和答题卡都是 1440 那两块 */}
        {project?.lead && (
          <PhoneConversationView
            lead={project.lead}
            asking={askingCount}
            isDisconnected={isDisconnected}
            isTouch={isTouch}
            isKeyboardUp={isKeyboardUp}
            projectName={projectName}
            expanded={expanded}
            settled={cards.settled}
          />
        )}
      </div>

      {/* 底部块（#2352，#2354 固定在屏幕底改玻璃）：发送框那一块，第一行是「待你回答」或「领队等你定」，下面是输入行 */}
      <PhoneCompose
        dockRef={dockRef}
        pane={pane}
        isDisconnected={composeOff}
        isTouch={isTouch}
        isKeyboardUp={isKeyboardUp}
        onSendMessage={sendMessage}
        top={
          project?.lead ? (
            <PhoneDockRow
              lead={project.lead}
              isDisconnected={isDisconnected}
              isKeyboardUp={isKeyboardUp}
              projectName={projectName}
              cards={openCards}
              currentIndex={currentIndex}
              expanded={expanded}
              onToggle={handleToggle}
              onStep={handleStep}
            />
          ) : null
        }
      />

      {/* 屏幕最底短渐隐（#2353 把外壳那道在聊天页关掉了，聊天页自己画，#2354） */}
      <div className={styles.fade} data-phone-fade="true" data-glass-bar="true" aria-hidden="true" />

      {/* 「工人和需求」面板：窄于 1024 从底部升起（模态），内容和宽屏同一份（#1642） */}
      {project ? (
        <LeadPanel
          ws={project.id}
          open={panelOpen}
          onOpenChange={onPanelOpenChange}
          segment={segment}
          onSegmentChange={onSegmentChange}
          side={false}
        />
      ) : null}
    </div>
  );
}

export default PhoneWorkbench;
