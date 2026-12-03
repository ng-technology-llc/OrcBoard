import React, { useEffect, useState } from 'react';
import { usePeek, type PeekCadence } from '../../api/peek';
import { formatAgo, terminalTail, TERMINAL_TAIL_LINES } from './format';
import './worker-row.css';

export interface TerminalBlockProps {
  /** 窗格名 */
  pane: string;
  /** 是否在刷新：展开且未暂停时为 true（约每 2 秒读一次），暂停时为 false（不再读） */
  live: boolean;
  /** 暂停时点「已暂停 · 点此继续」 */
  onResume?: () => void;
}

/** 每秒取一次当前时刻，只用来刷新「N 秒前」的写法。 */
function useNow(intervalMs: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), intervalMs);
    return () => clearInterval(timer);
  }, [intervalMs]);
  return now;
}

/**
 * 工人行原位展开的终端块：窗口最后 15 行非空文字，纯文本显示。
 * 读取只经由 api/peek.ts 的 usePeek；暂停或收起时不发请求。
 */
export function TerminalBlock({ pane, live, onResume }: TerminalBlockProps): React.JSX.Element {
  const cadence: PeekCadence = live ? '2s' : 'manual';
  const query = usePeek(pane, cadence, { enabled: live });
  const now = useNow(1000);

  const hasText = query.data !== undefined;
  const failed = query.isError;
  const readAgo = query.dataUpdatedAt > 0
    ? formatAgo(Math.floor((now - query.dataUpdatedAt) / 1000))
    : '';

  let label: string;
  if (failed && hasText) {
    label = `无法读取终端 · 以下为 ${readAgo}的内容`;
  } else if (failed) {
    label = '无法读取终端';
  } else if (hasText) {
    label = `终端实况（最后 ${TERMINAL_TAIL_LINES} 行）· ${readAgo}`;
  } else {
    label = '读取中…';
  }

  const text = query.data !== undefined ? terminalTail(query.data.text) : '';

  return (
    <div
      className={`wr-term${failed ? ' wr-term-stale' : ''}`}
      data-testid="worker-term"
      data-pane={pane}
      data-live={live ? 'true' : 'false'}
    >
      <div className="wr-term-head">
        {live ? (
          <span className="wr-term-label">{label}</span>
        ) : (
          <button type="button" className="wr-term-resume" onClick={onResume}>
            已暂停 · 点此继续
          </button>
        )}
      </div>
      {hasText ? (
        <pre className="wr-term-text">{text || '（屏幕为空）'}</pre>
      ) : null}
    </div>
  );
}
