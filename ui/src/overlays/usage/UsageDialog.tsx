/**
 * 模型用量面板（overlays/usage，地址 `#usage`）。
 *
 * 依据：docs/design/usage-panel.md「入口与外框」「展示内容」，样稿 #2381 usage-now.html 第 1 块（#2355）。
 * 外框经 ui/Sheet：窄于 1024 从底部升起（拖动条、标题靠左、白色圆形关闭键），≥1024 和模型设置一样居中浮卡；
 * Esc、关闭键、点外面回到原画面，焦点回打开它的按钮（app/OverlayHost）。
 * 内容：最上面「总览」，再每个工具一组（组标题在白块外，账号都在一个白块里）；判定、文字、颜色档、排序
 * 一律用 model/usage.ts（#2384），界面不自算。
 * 不变式：没有类型断言（as const 除外）；不直接引用 Radix；不引用别的画面或 app/。
 */

import { Fragment, useEffect, useRef, useState } from 'react';
import { useRefreshUsage, useUsage } from '../../api/endpoints/usage';
import type { UsageAccount, UsageTool, UsageWindow } from '../../api/gen/endpoints/usage';
import { ago } from '../../model/time';
import {
  footerText,
  fullLineText,
  groupLimitedText,
  judgeAccount,
  levelOf,
  limitedText,
  overviewOf,
  overviewText,
  readAtText,
  remainText,
  remainingOf,
  resetText,
  seenText,
  sortAccounts,
  visibleTools,
  windowFull,
  windowName,
  type UsageOverviewItem,
} from '../../model/usage';
import { Text } from '../../parts/Text';
import { Sheet } from '../../ui/Sheet';
import './usage.css';

/** 与 app/OverlayHost.tsx 的 OVERLAY_CLOSE_EVENT 同名（弹层不引用 app/） */
const CLOSE_EVENT = 'ab-overlay-close';
const USAGE_OVERLAY_ID = 'usage';
const REFRESH_POLL_MS = 5000;
const MAX_TIMEOUT_MS = 2_147_483_647;

function OverviewGroup({ items }: { items: readonly UsageOverviewItem[] }) {
  return (
    <section className="usage-group" data-usage-overview="">
      <h3 className="usage-group__title">总览</h3>
      <div className="usage-card usage-ov">
        {items.map((item) => {
          const { detail } = overviewText(item);
          const countClass = item.usable === 0 ? 'usage-ov__count usage-ov__count--zero' : 'usage-ov__count';
          return (
            <div className="usage-ov__item" key={item.name} data-usage-overview-item="">
              <div className="usage-ov__line">
                <Text className="usage-ov__name">{item.name}</Text>
                <span className={countClass}>{`可用 ${item.usable}/${item.total}`}</span>
              </div>
              {detail ? <div className="usage-ov__detail">{detail}</div> : null}
            </div>
          );
        })}
      </div>
    </section>
  );
}

function WindowRow({ w, account, nowMs }: { w: UsageWindow; account: UsageAccount; nowMs: number }) {
  const reset = resetText(w, nowMs);
  const left = remainingOf(w);
  const level = levelOf(w, account, nowMs);
  const rowClass = windowFull(w, account, nowMs) ? 'usage-win usage-win--full' : 'usage-win';
  return (
    <div className={rowClass} data-usage-window={w.key} data-usage-level={level}>
      <div className="usage-win__title">
        <span className="usage-win__name">
          <Text>{windowName(w)}</Text>
        </span>
        {reset ? (
          <span className="usage-win__reset" data-usage-reset="">
            {reset}
          </span>
        ) : null}
      </div>
      <span className="usage-win__bar" data-usage-bar="" aria-hidden="true">
        <span className={`usage-win__fill usage-win__fill--${level}`} data-usage-fill="" style={{ width: `${left}%` }} />
      </span>
      <span className="usage-win__pct" data-usage-pct="">
        {remainText(w)}
      </span>
    </div>
  );
}

/** 窗口一段段列出；agy 某组被限流时，在这一组最后一个窗口下面写「<组名> 额度已满，… 恢复」（#2427） */
function WindowList({ account, nowMs }: { account: UsageAccount; nowMs: number }) {
  const ws = account.windows;
  return (
    <div className="usage-acct__windows">
      {ws.map((w, i) => {
        const next = ws[i + 1];
        const groupEnds = w.group != null && (next === undefined || next.group !== w.group);
        const limited = groupEnds && w.group != null ? groupLimitedText(account, w.group, nowMs) : '';
        return (
          <Fragment key={w.key}>
            <WindowRow w={w} account={account} nowMs={nowMs} />
            {limited ? <p className="usage-win__limited">{limited}</p> : null}
          </Fragment>
        );
      })}
    </div>
  );
}

function AccountBlock({ account, nowMs }: { account: UsageAccount; nowMs: number }) {
  const nameText = account.plan ? `${account.label} · ${account.plan}` : account.label;
  const full = judgeAccount(account, nowMs).full;
  const blockClass = [
    'usage-acct',
    account.active ? 'usage-acct--active' : '',
    account.stale ? 'usage-acct--stale' : '',
    full ? 'usage-acct--full' : '',
  ]
    .filter(Boolean)
    .join(' ');
  const name = (
    <div className="usage-acct__name" data-usage-name="">
      <Text>{nameText}</Text>
    </div>
  );
  const badge = account.active ? <span className="usage-acct__badge">当前账号</span> : null;

  // 整号用满：只两行（账号名、fullLineText 那一行），不列窗口；「额度已满，…」由那一行代替
  if (full) {
    return (
      <div className={blockClass} data-usage-account={account.number}>
        {name}
        <div className="usage-acct__tags">
          {badge}
          <span className="usage-acct__full">{fullLineText(account, nowMs)}</span>
        </div>
      </div>
    );
  }

  const limited = limitedText(account, nowMs);
  return (
    <div className={blockClass} data-usage-account={account.number}>
      {name}
      <div className="usage-acct__tags">
        {badge}
        {account.stale ? <span className="usage-acct__stale">读数陈旧</span> : null}
        {account.windows_in_use > 0 ? (
          <span className="usage-acct__inuse">{`${account.windows_in_use} 个窗口使用中`}</span>
        ) : null}
        <span className="usage-acct__seen" data-usage-seen="">
          {seenText(account, nowMs)}
        </span>
      </div>

      {account.windows.length > 0 ? <WindowList account={account} nowMs={nowMs} /> : null}

      {account.problem ? (
        <p className="usage-acct__note">
          <Text>{account.problem}</Text>
        </p>
      ) : null}
      {account.disabled ? <p className="usage-acct__note">已停用</p> : null}
      {limited ? <p className="usage-acct__note">{limited}</p> : null}
    </div>
  );
}

function ToolSection({ tool, nowMs }: { tool: UsageTool; nowMs: number }) {
  const accounts = sortAccounts(tool.accounts, nowMs);
  const emptyHint =
    tool.id === 'claude'
      ? '未添加账号（在终端运行 cswap add）'
      : '未添加账号（在终端运行 agy-swap add）';

  return (
    <section className="usage-group" data-usage-tool={tool.id}>
      <h3 className="usage-group__title">
        <Text>{tool.name}</Text>
      </h3>
      <div className="usage-card">
        {tool.error ? (
          <p className="usage-tool__error">
            <Text>{tool.error}</Text>
            {tool.read_at != null ? `，显示的是 ${ago(tool.read_at, nowMs)}的读数` : ''}
          </p>
        ) : null}
        {accounts.length === 0 ? (
          <p className="usage-tool__empty">{emptyHint}</p>
        ) : (
          <div className="usage-tool__list">
            {accounts.map((account) => (
              <AccountBlock key={account.number} account={account} nowMs={nowMs} />
            ))}
          </div>
        )}
      </div>
    </section>
  );
}

export function UsageDialog() {
  const [pollInterval, setPollInterval] = useState<number | false>(false);
  const usage = useUsage({ enabled: true, refetchInterval: pollInterval });
  const refreshMutation = useRefreshUsage();
  const [nowMs, setNowMs] = useState<number>(() => Date.now());
  const refreshLockRef = useRef(false);

  const data = usage.data;
  const backendRefreshing = Boolean(data?.refreshing);

  useEffect(() => {
    setPollInterval(backendRefreshing ? REFRESH_POLL_MS : false);
  }, [backendRefreshing]);

  useEffect(() => {
    setNowMs(Date.now());
  }, [usage.dataUpdatedAt]);

  const readyAtMs = data?.refresh_ready_at != null ? data.refresh_ready_at * 1000 : null;
  useEffect(() => {
    if (readyAtMs === null) return;
    const remaining = readyAtMs - Date.now();
    if (remaining <= 0) return;
    const timer = window.setTimeout(() => {
      setNowMs(Date.now());
    }, Math.min(Math.ceil(remaining), MAX_TIMEOUT_MS));
    return () => window.clearTimeout(timer);
  }, [readyAtMs, nowMs]);

  const isRefreshing = backendRefreshing || refreshMutation.isPending;
  const isCooldown = readyAtMs !== null && readyAtMs > nowMs;
  const isRefreshDisabled = isRefreshing || isCooldown;

  function handleOpenChange(open: boolean) {
    if (open) return;
    window.dispatchEvent(new CustomEvent(CLOSE_EVENT, { detail: USAGE_OVERLAY_ID }));
  }

  function handleRefresh() {
    if (isRefreshDisabled || refreshLockRef.current) return;
    refreshLockRef.current = true;
    refreshMutation.mutate(undefined, {
      onSettled: () => {
        refreshLockRef.current = false;
        setNowMs(Date.now());
      },
    });
  }

  const tools = data?.tools ?? [];
  const overview = overviewOf(visibleTools(data), nowMs);
  const footer = footerText(tools);

  return (
    <Sheet open onOpenChange={handleOpenChange} title="模型用量" className="usage-sheet">
      <div className="usage-bar">
        <span className="usage-bar__checked">{readAtText(data?.checked_at ?? null, nowMs)}</span>
        <button
          type="button"
          className="usage-bar__refresh"
          disabled={isRefreshDisabled}
          onClick={handleRefresh}
        >
          {isRefreshing ? '刷新中' : '刷新'}
        </button>
      </div>

      {usage.isError && !data ? (
        <p className="usage-tool__error" role="alert">
          无法读取模型用量
        </p>
      ) : null}

      {overview.length > 0 ? <OverviewGroup items={overview} /> : null}

      {tools.map((tool) => (
        <ToolSection key={tool.id} tool={tool} nowMs={nowMs} />
      ))}

      {footer ? (
        <footer className="usage-foot">
          <Text>{footer}</Text>
        </footer>
      ) : null}
    </Sheet>
  );
}

export default UsageDialog;
