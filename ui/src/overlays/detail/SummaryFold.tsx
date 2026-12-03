/**
 * 侧栏里的「概括」：默认折成一行「概括 ▸」，点开才请求模型概括（GET /api/reply-summary）。
 *
 * - pending：「正在概括…」，每 3 秒轮询一次，完成后停止；
 * - ready：markdown 正文，下面写「由 <模型名> 生成」；stale 时写「更新中…」并每 3 秒轮询；
 *   就绪且未过期时，展开期间每 30 秒复查一次；
 * - error：就地写「概括失败：<原因>」，不切换页签，点开的人可以再看；
 * - 侧栏关闭（组件卸载）后，所有轮询立即停止。
 * 概括正文走 parts/messages 的 Markdown（已净化），模型名和错误文字都是纯文本。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useState, type ReactElement } from 'react';
import { useQuery, type UseQueryResult } from '@tanstack/react-query';
import { fetchReplySummary } from '../../api/endpoints/reply-summary';
import type { ApiReplySummary } from '../../api/gen/endpoints/reply-summary';
import { Text } from '../../parts/Text';
import { Markdown } from '../../parts/messages/Markdown';
import { ModelName } from '../../parts/tags';

export const SUMMARY_PENDING_POLL_MS = 3000;
export const SUMMARY_READY_RECHECK_MS = 30000;

/** 轮询节奏：生成中或陈旧时每 3 秒，就绪且未过期时每 30 秒，其余不轮询。 */
export function summaryPollInterval(data: ApiReplySummary | undefined): number | false {
  if (!data) return false;
  if (data.state === 'pending' || data.stale) return SUMMARY_PENDING_POLL_MS;
  if (data.state === 'ready') return SUMMARY_READY_RECHECK_MS;
  return false;
}

export interface SummaryFoldProps {
  pane: string;
  /** 侧栏是否开着；关闭后不再请求 */
  live: boolean;
}

export function SummaryFold({ pane, live }: SummaryFoldProps): ReactElement {
  const [open, setOpen] = useState(false);
  const enabled = open && live && Boolean(pane);

  const query = useQuery({
    queryKey: ['reply-summary', pane] as const,
    queryFn: ({ signal }) => fetchReplySummary({ pane }, { signal }),
    enabled,
    retry: false,
    refetchInterval: (q) => summaryPollInterval(q.state.data),
    refetchIntervalInBackground: false,
  });

  return (
    <section className="detail-summary" data-testid="detail-summary">
      <button
        type="button"
        className="detail-summary__toggle"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        {open ? '概括 ▾' : '概括 ▸'}
      </button>
      {open ? <SummaryBody query={query} /> : null}
    </section>
  );
}

interface SummaryBodyProps {
  query: UseQueryResult<ApiReplySummary, Error>;
}

function SummaryBody({ query }: SummaryBodyProps): ReactElement {
  if (query.isError && !query.data) {
    return <p className="detail-summary__error" role="alert">概括失败：<Text>{query.error?.message}</Text></p>;
  }
  const data = query.data;
  if (!data) {
    return <p className="detail-summary__pending">正在概括…</p>;
  }
  if (data.state === 'pending') {
    return <p className="detail-summary__pending">正在概括…</p>;
  }
  if (data.state === 'error') {
    return (
      <p className="detail-summary__error" role="alert">
        概括失败：<Text>{data.error ?? '未知原因'}</Text>
      </p>
    );
  }
  if (data.state === 'none') {
    return <p className="detail-summary__pending">还没有可概括的内容</p>;
  }
  return (
    <div className="detail-summary__body">
      <Markdown text={data.summary ?? ''} />
      <p className="detail-summary__meta">
        {'由 '}
        <ModelName model={data.model_name ?? data.model ?? null} />
        {' 生成'}
        {data.stale ? ' · 更新中…' : ''}
      </p>
    </div>
  );
}
