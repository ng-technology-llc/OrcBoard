/**
 * 外壳（Shell）总容器组件
 *
 * 规范：照 S04/S05 验收标准：
 * - 结合 useWidth() 实现六档宽度自适应：
 *   < 1024 窄屏：无左栏，吸顶顶栏 + 底部四入口常驻导航条 + 更多抽屉
 *   >= 1024 宽屏：浮起的侧栏卡（264 宽、离视口边 16），内容区从卡右边 +16 起（#1633）
 *   >= 1920 超宽：左栏与内容栏整体居中，多余留白均分于最外两侧（B-shell-119, B-shell-9500）
 * - 挂载 HeartbeatBanner、TopBar、Rail、BottomNav、MoreDialog、RouteRenderer
 * - 统一断线样式（反色吸顶横幅、主内容区不降透明度、红色收回为灰色）
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useWidth } from '../ui/breakpoints';
import { BOARD_QUERY_KEY, fetchBoard, useBoard } from '../api/board';
import { useUsage } from '../api/endpoints/usage';
import { useRouter, RouteRenderer } from './router';
import { LayersProvider } from '../ui/Layers';
import { Rail } from './Rail';
import { BottomNav } from './BottomNav';
import { useSoftKeyboard } from './softKeyboard';
import { SoftKeyboardProvider } from '../ui/softKeyboardContext';
import { HeartbeatBanner } from './Heartbeat';
import { OverlayHost } from './OverlayHost';
import { PageHead, usePageHeadOwned } from '../ui/PageHead';
import { headerTitle, projectNameOf } from './pageTitle';
import { BoardNotice, boardNoticeKind } from './BoardNotice';
import { UpdateNotice } from './UpdateNotice';
import { useScrollRestore } from './scroll-restore';
import { LoadErrorBoundary } from './LoadError';
import { lazyScreen } from './lazy-screen';
import type { MoreDialogProps } from './MoreDialog';
import type { TopBarProps } from './TopBar';
import './shell.css';

// 「更多」抽屉与窄屏玻璃页头只在窄屏时才用到，挪出首屏按需加载（#1244 同款）
const MoreDialog = lazyScreen<MoreDialogProps>(() => import('./MoreDialog').then((mod) => ({ default: mod.MoreDialog })), {
  placeholder: null,
  sync: true,
});
const TopBar = lazyScreen<TopBarProps>(() => import('./TopBar').then((mod) => ({ default: mod.TopBar })), {
  placeholder: null,
  sync: true,
});

export interface ShellProps {
  children?: React.ReactNode;
}

const USAGE_POLL_INTERVAL_MS = 60_000;

/** 无障碍「跳到主要内容」：页面里第一个能聚焦的元素（B-shell-9510） */
function SkipLink() {
  const [focused, setFocused] = useState(false);
  return (
    <a
      href="#main-content"
      className={focused ? 'skip-link skip-link--focused' : 'skip-link'}
      data-skip-link="true"
      onFocus={() => setFocused(true)}
      onBlur={() => setFocused(false)}
      onClick={(e) => {
        e.preventDefault();
        document.getElementById('main-content')?.focus();
      }}
    >
      跳到主要内容
    </a>
  );
}

// 浏览器自己的 ResizeObserver 循环告警只是把布局推迟到下一帧，不算页面出错，不出横幅（#2494）；只认整句，句末句点可有可无
const BENIGN_WINDOW_ERROR = /^\s*ResizeObserver loop (completed with undelivered notifications|limit exceeded)\.?\s*$/;

export function Shell({ children }: ShellProps) {
  const { isNarrow, railWidth } = useWidth();
  const { data: board, isDisconnected } = useBoard();
  useUsage({ refetchInterval: USAGE_POLL_INTERVAL_MS });
  // 只看缓存里最近一次成功取到看板的时刻，不另发请求（enabled: false）；用来判断「又成功渲染了一轮」
  const { dataUpdatedAt } = useQuery({
    queryKey: BOARD_QUERY_KEY,
    queryFn: ({ signal }) => fetchBoard({ signal }),
    enabled: false,
  });
  const { hash, route, navigate, navigateBack } = useRouter();

  // 整页刷新后恢复折叠状态之外的滚动距离（B-shell-9511）
  useScrollRestore(hash);

  const [isMoreOpen, setIsMoreOpen] = useState(false);
  const [moreOpenerEl, setMoreOpenerEl] = useState<HTMLElement | null>(null);
  // 页面渲染出错：只写出错信息的第一行，不当成断线（B-shell-031）；下一次成功取到看板就收起（B-shell-032）
  const [renderError, setRenderError] = useState<string | null>(null);

  useEffect(() => {
    function firstLine(text: string): string {
      return text.split('\n')[0]?.trim() || '未知错误';
    }
    function handleError(event: ErrorEvent) {
      const text = event.error instanceof Error ? event.error.message : event.message;
      if (BENIGN_WINDOW_ERROR.test(text)) {
        return;
      }
      setRenderError(firstLine(text));
    }
    function handleRejection(event: PromiseRejectionEvent) {
      const reason: unknown = event.reason;
      setRenderError(firstLine(reason instanceof Error ? reason.message : String(reason)));
    }
    window.addEventListener('error', handleError);
    window.addEventListener('unhandledrejection', handleRejection);
    return () => {
      window.removeEventListener('error', handleError);
      window.removeEventListener('unhandledrejection', handleRejection);
    };
  }, []);

  useEffect(() => {
    setRenderError(null);
  }, [dataUpdatedAt]);

  const isWorkbench = route.routeId === 'workbench';
  // 工作台顶栏写项目名：地址 #leads/<工作区> 里的工作区换成看板里的项目名（B-shell-136）
  const wsInHash = route.params.project || route.params.ws || hash.replace(/^#\/?/, '').split('?')[0]?.split('/')[1];
  const wsProject = board?.board?.projects?.find((p) => p.id === wsInHash);
  // 第一次取到看板之前：顶栏不写地址里的项目编号，页名里的「· 编号」也去掉（#1529）
  const boardPending = board === undefined;
  const projectName = wsProject ? wsProject.name || wsProject.id : boardPending ? undefined : wsInHash;
  const titleRoute =
    boardPending && route.params.ws ? { ...route, title: route.title.replace(`· ${route.params.ws}`, '').trim() } : route;

  function handleOpenMore(e?: React.MouseEvent<HTMLElement>) {
    if (e?.currentTarget) {
      setMoreOpenerEl(e.currentTarget);
    }
    setIsMoreOpen(true);
  }

  function handleCloseMore() {
    setIsMoreOpen(false);
  }

  function handleOpenModels() {
    navigate('#models');
  }

  // 宽屏没有外壳顶栏：页名由各页主栏上方的页头写；这一页自己的页头没挂上时，外壳画一个兜底页头（#1950）
  const pageHeadOwned = usePageHeadOwned();
  const pageTitle = headerTitle(titleRoute, route.params.ws ? projectNameOf(board?.board?.projects, route.params.ws) : undefined);

  const softKeyboard = useSoftKeyboard();
  const keyboardUp = softKeyboard.isKeyboardUp;
  // 窄屏底部导航：软键盘弹起时收起；聊天页（工作台路由，含开着 #models 等浮层时）不画，返回用左上角（#2353）
  const showBottomNav = isNarrow && !keyboardUp && !isWorkbench;

  return (
    <SoftKeyboardProvider value={softKeyboard}>
    <LayersProvider onNavigateBack={navigateBack}>
      <div
        data-shell-root="true"
        data-theme-container="true"
        data-disconnected={isDisconnected}
      >
        {/* 页面里第一个能聚焦的元素（B-shell-9510） */}
        <SkipLink />

        {/* 全局吸顶横幅（断线、构建失败、页面出错） */}
        <HeartbeatBanner
          board={board}
          isDisconnected={isDisconnected}
          isMobile={isNarrow}
          renderError={renderError}
        />

        {/* 外壳主体容器：超宽时整体居中（B-shell-119, B-shell-9500） */}
        <div data-shell-container="true">
          {/* 宽屏左栏 */}
          {!isNarrow && (
            <Rail
              board={board}
              currentRoute={hash}
              isDisconnected={isDisconnected}
              railWidth={railWidth}
              onNavigate={navigate}
              onOpenModels={handleOpenModels}
            />
          )}

          {/* 右侧主区域 */}
          <div className="shell-main">
            {/* 玻璃页头只在窄屏画，留在主区外、绝对定位浮在主区上面；宽屏没有，页名由各页自己的页头写（#1936、#1950、#2346） */}
            {/* 页头是单独下载的代码：下载失败只在这里出「这一页没加载出来」，外壳其余部分照常画（同下面的更多抽屉） */}
            {isNarrow && (
              <LoadErrorBoundary onRetry={() => window.location.reload()}>
                <TopBar
                  board={board}
                  pageTitle={pageTitle}
                  isWorkbench={isWorkbench}
                  isProject={route.routeId === 'project'}
                  projectName={projectName}
                  isDisconnected={isDisconnected}
                  showNav={showBottomNav}
                  onBack={navigateBack}
                />
              </LoadErrorBoundary>
            )}

            {/* 主要内容区域 */}
            <main id="main-content" tabIndex={-1}>
              {/* 有新版本、但手上还有没发的话：出提示条，不自动重载（B-shell-304 ～ B-shell-306） */}
              <UpdateNotice />
              {/* 宽屏兜底页头：这一页自己的页头没挂上（没画出来、代码还在下载、看板提示页）时写页名，不按路由排除 */}
              {!isNarrow && !pageHeadOwned && <PageHead fallback title={pageTitle} />}
              {board && boardNoticeKind(board) ? <BoardNotice board={board} /> : children || <RouteRenderer />}
            </main>
          </div>
        </div>

        {/* 窄屏底部常驻导航；软键盘弹起时收起，给输入区让出地方；聊天页不画（#2353） */}
        {showBottomNav && (
          <BottomNav
            board={board}
            currentRoute={hash}
            isDisconnected={isDisconnected}
            onNavigate={navigate}
            onOpenMore={handleOpenMore}
          />
        )}

        {/* 窄屏更多操作抽屉：点开时才下载、开着时才挂载（关着时它本就不画任何东西）；代码拿不到时和弹层一样整页重来一次 */}
        {isNarrow && isMoreOpen && (
          <LoadErrorBoundary onRetry={() => window.location.reload()}>
            <MoreDialog
              isOpen={isMoreOpen}
              onClose={handleCloseMore}
              openerEl={moreOpenerEl}
              onNavigate={navigate}
              onOpenModels={handleOpenModels}
            />
          </LoadErrorBoundary>
        )}

        {/* 弹层宿主：地址是 #<弹层 id> 时叠在原画面上（#models） */}
        <OverlayHost hash={hash} />
      </div>
    </LayersProvider>
    </SoftKeyboardProvider>
  );
}

export default Shell;
