/**
 * 看板读不到数据时主区域里写的话（B-shell-228 ～ B-shell-236）
 *
 * 服务在跑、但这一轮没有看板数据（board 为 null）：Herdr 没启动、找不到 herdr 命令、读取 Herdr 失败，
 * 或者采集本身出错。每种都说人话，不叫人去敲 orcboard start，也不原样露出 Errno 之类的报错。
 * 样子：主区居中的一张卡（#1636）。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import type { Board } from '../api/types';

export const HERDR_INSTALL_COMMAND = 'curl -fsSL https://herdr.dev/install.sh | sh';

export type BoardNoticeKind = 'not_running' | 'missing' | 'error' | 'collect';

export function boardNoticeKind(board?: Board): BoardNoticeKind | null {
  if (!board || board.board !== null) return null;
  const state = board.herdr_state;
  if (state === 'not_running' || state === 'stopped') return 'not_running';
  if (state === 'missing') return 'missing';
  if (state === 'error') return 'error';
  if (typeof board.error === 'string' && board.error !== '') return 'collect';
  return null;
}

export function BoardNotice({ board }: { board: Board }) {
  const kind = boardNoticeKind(board);
  if (!kind) return null;
  const detail = board.error ?? '';
  const type = board.error_type ? `${board.error_type}: ` : '';

  return (
    <section
      data-board-notice={kind}
      aria-label="看板暂时没有数据"
      className="card shell-note shell-note--wide"
    >
      {kind === 'not_running' && <p>Herdr 还没启动。打开 Herdr 以后，这里会自动出现，不用刷新。</p>}
      {kind === 'missing' && (
        <>
          <p>这台机器上找不到 herdr 命令。装好以后，这里会自动出现，不用刷新。</p>
          <p>
            安装：<code>{HERDR_INSTALL_COMMAND}</code>
          </p>
        </>
      )}
      {kind === 'error' && <p>读取 Herdr 失败：{detail}</p>}
      {kind === 'collect' && (
        <p>
          看板在运行，但读取数据出错：{type}
          {detail}
        </p>
      )}
    </section>
  );
}

export default BoardNotice;
