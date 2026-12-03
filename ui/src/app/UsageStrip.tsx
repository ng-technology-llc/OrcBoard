/**
 * 左栏顶部和手机「更多」里的用量条（#2286 起；#2682 改成每个工具一行当前账号加一条进度条）
 *
 * 只读 React Query 的 ['usage'] 缓存（由 Shell.tsx 统一每 60 秒轮询，这里 enabled: false 不另发请求）；
 * visibleTools 为空时不占任何位置；判定和文字全部来自 model/usage.ts 的 stripRowsOf／stripAccountName／levelOf／fullLineText。
 * 颜色：进度条按 levelOf 红黄灰绿（读数陈旧一律 --ink-3）。
 *
 * 不变式：除 as const 外禁止一切类型断言；文件不超过 400 行。
 */

import { useUsage } from '../api/endpoints/usage';
import {
  fullLineText,
  levelOf,
  remainingOf,
  remainText,
  stripAccountName,
  stripAriaLabel,
  stripRowsOf,
  visibleTools,
  windowName,
  type UsageStripRow,
} from '../model/usage';
import { Text } from '../parts/Text';
import { useRouter } from './router';

export interface UsageStripProps {
  variant: 'rail' | 'drawer';
}

function StripRow({ row, nowMs }: { row: UsageStripRow; nowMs: number }) {
  const accountName = stripAccountName(row.account);
  const w = row.window;
  const full = w ? '' : fullLineText(row.account, nowMs);
  const level = w ? levelOf(w, row.account, nowMs) : null;
  const left = w ? remainingOf(w) : 0;

  return (
    <span className="usage-strip__row" data-usage-strip-row={row.tool.id}>
      <span className="usage-strip__head" title={accountName}>
        <Text className="usage-strip__tool">{row.tool.name}</Text>
        {' · '}
        <Text>{accountName}</Text>
      </span>
      {w && level ? (
        <span className="usage-strip__second">
          <span className="usage-strip__bar" data-usage-strip-bar="" aria-hidden="true">
            <span
              className={`usage-strip__fill usage-strip__fill--${level}`}
              data-usage-strip-fill=""
              style={{ width: `${left}%` }}
            />
          </span>
          <span className="usage-strip__win">
            <Text>{windowName(w)}</Text>
            {` ${remainText(w)}`}
          </span>
        </span>
      ) : full ? (
        <span className="usage-strip__full">{full}</span>
      ) : null}
    </span>
  );
}

export function UsageStrip({ variant }: UsageStripProps) {
  const { data } = useUsage({ enabled: false });
  const { navigate } = useRouter();

  const nowMs = Date.now();
  const rows = stripRowsOf(visibleTools(data), nowMs);
  if (rows.length === 0) return null;

  const content = rows.map((row) => <StripRow row={row} nowMs={nowMs} key={row.tool.id} />);

  if (variant === 'drawer') {
    return <span className="group-row__sub usage-strip usage-strip--drawer">{content}</span>;
  }

  return (
    <button
      type="button"
      data-usage-strip=""
      className="rail__usage usage-strip usage-strip--rail"
      aria-label={stripAriaLabel(rows, nowMs)}
      onClick={() => navigate('#usage')}
    >
      {content}
    </button>
  );
}

export default UsageStrip;
