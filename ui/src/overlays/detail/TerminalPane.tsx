/**
 * 侧栏里的终端实况：终端在前、整宽、内部滚动。
 *
 * 标题写读取时刻「终端实况 · N 秒前」，秒数每秒走；读失败时保留上一次的文字，
 * 标题换成「无法读取终端 · 上次是 N 秒前」并标为陈旧。
 * 读取只经由 api/peek.ts 的 usePeek，侧栏打开期间每 2 秒读一次。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useState, type ReactElement } from 'react';
import { usePeek } from '../../api/peek';
import { formatAgo } from '../../parts/worker-row/format';

export interface TerminalPaneProps {
  pane: string;
}

/**
 * 定时取一次当前时刻，只用来刷新「N 秒前」。
 * 间隔取 250 毫秒：读取每 2 秒一次，如果时钟也是整秒走，两者会对齐，秒数会一直停在 0。
 */
function useNow(intervalMs: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return now;
}

/** 去掉末尾的空行，保留其余内容原样（不解析标记）。 */
export function trimTrailingBlank(text: string): string {
  return text.replace(/\s+$/u, '');
}

export function TerminalPane({ pane }: TerminalPaneProps): ReactElement {
  const query = usePeek(pane, '2s', { enabled: Boolean(pane) });
  const now = useNow(250);

  const hasText = query.data !== undefined;
  const failed = query.isError;
  const readSeconds = query.dataUpdatedAt > 0
    ? Math.floor((now - query.dataUpdatedAt) / 1000)
    : 0;
  const readAgo = formatAgo(readSeconds);

  let label: string;
  if (failed && hasText) {
    label = `无法读取终端 · 上次是 ${readAgo}`;
  } else if (failed) {
    label = '无法读取终端';
  } else if (hasText) {
    label = `终端实况 · ${readAgo}`;
  } else {
    label = '终端实况 · 读取中…';
  }

  // 回包不是字符串时当作没有终端文字，不让整个侧栏崩掉
  const raw = hasText && typeof query.data.text === 'string' ? query.data.text : '';
  const text = trimTrailingBlank(raw);

  return (
    <section
      className={`detail-term${failed ? ' detail-term--stale' : ''}`}
      data-testid="detail-terminal"
      data-pane={pane}
      aria-label="终端"
    >
      <h3 className="detail-term__head">{label}</h3>
      {hasText ? (
        <pre className="detail-term__text" tabIndex={0}>{text || '（屏幕为空）'}</pre>
      ) : null}
    </section>
  );
}
