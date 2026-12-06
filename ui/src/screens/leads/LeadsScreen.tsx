/**
 * 领队列表页（#leads）
 *
 * 依据：docs/design/shell.md「领队列表页（#leads）」；
 * 样子照样稿 A 第 5、11 张（#1653，#1621 方案 2.6）。
 * - 一栏，最宽 720；宽屏左边和首页正文对齐，窄屏页边 16（leads.css）；
 * - 页头一行小字小结；有领队的项目放一组白底分组列表，每行 44 圆头像、名字 17 加粗、第二行 15 灰一句状态
 *   （只有红、琥珀、蓝写状态词，其余只留记号）；未设置领队的项目另一组「未设置领队」；
 * - 点一行进那位领队的工作台（#leads/<项目>）；点未设置领队的项目进项目页；
 * - 「异常自动转交领队」开关在页底单独一组「设置」，用公共开关行；
 * - 宽屏页名「领队」和小结由这一页自己的页头画（居中在 720 列上方，#1953）；窄屏页名在顶栏，小结行照旧在列表上面。
 *
 * 不变式：没有类型断言（as const 除外）；数数只经 model/counts.ts；不引用 Radix。
 */

import { useQueryClient } from '@tanstack/react-query';
import { railPinAction } from '../../actions/rail-pin';
import { useAction } from '../../actions/useAction';
import { BOARD_QUERY_KEY, useBoard } from '../../api/board';
import { useHandledStore } from '../../parts/handled/handled';
import { PinIcon } from '../../parts/PinIcon';
import { StatusWord } from '../../parts/words';
import { Text } from '../../parts/Text';
import {
  autoNotifyEnabled,
  avatarText,
  buildLeadList,
  leadSummaryLine,
  type LeadListRow,
  type UnassignedRow,
} from './leadRows';
import { AutoNotifySwitch } from '../../parts/AutoNotifySwitch';
import { PageHead } from '../../ui/PageHead';
import { useWidth } from '../../ui/useWidth';
import './leads.css';

/**
 * 文字层（textContent）里记号与文字之间留一个空格，写法同左栏与其它画面（「● 待你回答 1」，#1303）。
 * 肉眼上的间距仍由 leads.css 的 .sw-mark 外边距负责；尾随空格在 flex 里会折掉，不会叠成两份。
 */
function markWithGap(mark: string): string {
  return `${mark} `;
}

/** 圆头像：字由 avatarText 算，和左栏、聊天页页头同一套（#1761）；读屏不读（名字就在旁边） */
function Avatar({ name }: { name: string }): React.JSX.Element {
  const initials = avatarText(name);
  return (
    <span className="leads__avatar" data-initials={initials} aria-hidden="true">
      {initials}
    </span>
  );
}

/** 置顶的行尾的实心钉（#1941）：44×44 的开关按钮，点了取消置顶；和进工作台的链接是兄弟，点它不会跳走 */
function PinToggle({ row, onUnpin }: { row: LeadListRow; onUnpin: (id: string) => void }): React.JSX.Element {
  return (
    <button
      type="button"
      className="leads__pin"
      data-pin-toggle={row.id}
      aria-label={`置顶 ${row.name}`}
      aria-pressed={true}
      title="取消置顶"
      onClick={() => onUnpin(row.id)}
    >
      <PinIcon solid />
    </button>
  );
}

function LeadLink({
  row,
  isDisconnected,
  onUnpin,
}: {
  row: LeadListRow;
  isDisconnected: boolean;
  onUnpin: (id: string) => void;
}): React.JSX.Element {
  const mon = row.monitor;
  const showMonitorSub = Boolean(mon && (mon.level !== 'normal' || mon.paused || mon.inspecting));
  const showRestrainedNormal = Boolean(mon && !showMonitorSub);

  return (
    <li className={row.pinned ? 'leads__item leads__item--pinned' : 'leads__item'}>
      <a
        className="group-row leads__row"
        href={`#leads/${encodeURIComponent(row.id)}`}
        data-lead-pick={row.id}
        data-need={row.need ? 1 : 0}
        data-monitor-level={mon?.level}
      >
        <Avatar name={row.name} />
        <span className="group-row__main">
          <span className="group-row__title leads__name">
            <Text>{row.name}</Text>
          </span>
          {!row.idle && (!showMonitorSub || row.wordShown || row.line !== '') && (
            <span
              className={
                row.wordShown
                  ? 'group-row__sub leads__second'
                  : 'group-row__sub leads__second leads__second--doing'
              }
            >
              <StatusWord
                status={{
                  tone: row.tone,
                  mark: markWithGap(row.mark),
                  word: row.word,
                }}
                className={row.wordShown ? 'leads__status' : 'leads__status leads__status--quiet'}
              />
              {row.wordShown && row.line !== '' && (
                <span className="leads__sep" aria-hidden="true">
                  {' · '}
                </span>
              )}
              {row.line !== '' && (
                <span className="leads__line">
                  <Text>{row.line}</Text>
                </span>
              )}
            </span>
          )}
          {mon && showMonitorSub && (
            <span
              className={`group-row__sub leads__monitor leads__monitor--${mon.level}`}
              data-testid={`lead-monitor-${row.id}`}
              data-monitor-level={mon.level}
            >
              <StatusWord
                status={{
                  tone: mon.tone,
                  mark: markWithGap(mon.mark),
                  word: mon.word,
                }}
                offline={isDisconnected}
                className="leads__health"
              />
              {mon.paused && (
                <span className="leads__monitor-paused">
                  {mon.mergePaused ? ' · 已暂停派单与自动合并' : ' · 已暂停派单'}
                </span>
              )}
              {mon.inspecting && <span className="leads__monitor-inspecting"> · 正在巡检…</span>}
              {mon.reason !== '' && (
                <span className="leads__monitor-reason">
                  {' · '}
                  <Text>{mon.reason}</Text>
                </span>
              )}
            </span>
          )}
        </span>
        {(row.idle || showRestrainedNormal) && (
          <span className="group-row__end leads__end">
            {row.idle && <span className="leads__idle">空闲</span>}
            {mon && showRestrainedNormal && (
              <span data-testid={`lead-monitor-${row.id}`} data-monitor-level={mon.level}>
                <StatusWord
                  status={{
                    tone: mon.tone,
                    mark: markWithGap(mon.mark),
                    word: mon.word,
                  }}
                  offline={isDisconnected}
                  className="leads__health leads__health--normal"
                />
              </span>
            )}
          </span>
        )}
      </a>
      {row.pinned && <PinToggle row={row} onUnpin={onUnpin} />}
    </li>
  );
}

function UnassignedLink({ row }: { row: UnassignedRow }): React.JSX.Element {
  return (
    <li className="leads__item">
      <a
        className="group-row leads__row leads__row--unassigned"
        href={`#${encodeURIComponent(row.id)}`}
        data-open-project={row.id}
        data-need={row.need ? 1 : 0}
      >
        <Avatar name={row.name} />
        <span className="group-row__main">
          <span className="group-row__title leads__name">
            <Text>{row.name}</Text>
          </span>
          <span className="group-row__sub leads__second">
            <StatusWord
              status={{
                tone: row.tone,
                mark: markWithGap(row.mark),
                word: row.word,
              }}
              className={row.wordShown ? 'leads__status' : 'leads__status leads__status--quiet'}
            />
          </span>
        </span>
      </a>
    </li>
  );
}

export function LeadsScreen(): React.JSX.Element {
  const { data: board, isDisconnected } = useBoard();
  const { handled } = useHandledStore();
  const model = buildLeadList(board, isDisconnected, handled);
  const { leads, unassigned } = model;
  const summary = leadSummaryLine(model);
  const { isNarrow } = useWidth();

  const queryClient = useQueryClient();
  const isRemote = board?.access?.remote === true;
  // 整张列表共用一个动作：冷却设为 0（同左栏），连点同一个由点击处的 isLoading 挡住
  const pin = useAction(railPinAction, {
    isOffline: isDisconnected,
    device: { remote: isRemote },
    cooldownMs: 0,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
    },
  });
  const unpin = (id: string): void => {
    if (pin.isLoading) return;
    void pin.run({ ws: id, pinned: false });
  };

  const subLine = (
    <p className="leads-head__sub" data-testid="leads-sub">
      {summary}
    </p>
  );

  return (
    <section className="leads" aria-label="领队">
      {/* #1953 / #2347：宽屏小结交给页头 PageHead；窄屏不再单画小结行，第一组改成组标题「有领队 N」 */}
      {!isNarrow && (
        <PageHead title="领队" sub={summary !== '' ? subLine : undefined} className="leads-page-head" />
      )}

      {leads.length > 0 ? (
        <>
          {isNarrow && (
            <h2 id="leads-group-title" className="group-title">
              {`有领队 ${leads.length}`}
            </h2>
          )}
          <ul className="group leads__list" aria-label="领队">
            {leads.map((row) => (
              <LeadLink key={row.id} row={row} isDisconnected={isDisconnected} onUnpin={unpin} />
            ))}
          </ul>
        </>
      ) : (
        <p className="leads__none" data-testid="leads-empty">
          暂无领队。项目设置领队后在这里显示。
        </p>
      )}

      {pin.errorMessage && (
        <p role="alert" className="leads__none leads__pin-error" data-pin-error="true">
          {pin.errorMessage}
        </p>
      )}

      {unassigned.length > 0 && (
        <section className="leads__unassigned" aria-labelledby="leads-unassigned-title">
          <h2 id="leads-unassigned-title" className="group-title leads__k">
            {`未设置领队 ${unassigned.length}`}
          </h2>
          <ul className="group leads__list" aria-label="未设置领队的项目">
            {unassigned.map((row) => (
              <UnassignedLink key={row.id} row={row} />
            ))}
          </ul>
        </section>
      )}

      {/* #1653 / #2347：开关挪到页底单独一组「设置」；#2604 远程和本机画同一个开关，停用原因只由开关部件写一次 */}
      {autoNotifyEnabled(board) !== null && (
        <section className="leads-settings" aria-labelledby="leads-settings-title" data-leads-settings="1">
          <h2 id="leads-settings-title" className="group-title">
            设置
          </h2>
          <div className="group leads-settings__group">
            <AutoNotifySwitch board={board} isDisconnected={isDisconnected} layout="row" />
          </div>
        </section>
      )}
    </section>
  );
}

export default LeadsScreen;
