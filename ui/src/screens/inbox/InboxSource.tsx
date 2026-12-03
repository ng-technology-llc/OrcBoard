/**
 * 待你决定卡里「领队最近一条 ▸」展开后的内容（纯展现部件；原来是右栏的「出处」，#1652 收进卡里）
 *
 * 规范：照 docs/design/inbox.md 第 27 行与 B-inbox-013/014：
 * - 展示项目领队的最新消息与「打开完整对话 ›」入口。
 * - 超过 120 字时折叠，提供「展开全文」。无消息时写「暂无对话」。
 * - 不变式：除 as const 外没有类型断言。文件不超过 400 行。
 */

import React, { useState } from 'react';
import type { Lead } from '../../api/gen/board';
import { clock } from '../../model/time';

export interface InboxSourceProps {
  projectId?: string;
  projectName?: string;
  lead?: Lead | null;
  onOpenConversation?: (projectId: string) => void;
}

export function InboxSource({
  projectId,
  projectName = '未命名项目',
  lead,
  onOpenConversation,
}: InboxSourceProps): React.JSX.Element {
  const [expanded, setExpanded] = useState(false);

  const rawText = lead?.activity?.said || lead?.operate?.said || '';
  const messageText = rawText.trim();
  const timeStr = clock(lead?.last_exchange?.lead?.at || lead?.report?.covered_at);
  const leadName = typeof lead?.name === 'string' ? lead.name.trim() : '';

  const isLong = messageText.length > 120;
  const displayText = isLong && !expanded ? `${messageText.slice(0, 120)}...` : messageText;

  const handleOpen = () => {
    if (!projectId) return;
    if (onOpenConversation) {
      onOpenConversation(projectId);
    } else {
      window.location.hash = `#leads/${encodeURIComponent(projectId)}`;
    }
  };

  return (
    <section className="ib-source" data-inbox-source>
      <p className="ib-source-who">
        {projectName} 的领队
        {leadName ? <> <span className="ib-source-lead">{leadName}</span></> : null}
        {timeStr ? ` · ${timeStr}` : ''}
      </p>
      {messageText ? (
        <div className="ib-source-content">
          <div className="ib-source-body">{displayText}</div>
          {isLong ? (
            <details
              className="ib-source-fold"
              open={expanded}
              onToggle={(e) => setExpanded(e.currentTarget.open)}
            >
              <summary>
                <span className="ib-fold-closed">展开全文</span>
                <span className="ib-fold-open">收起</span>
              </summary>
            </details>
          ) : null}
          <div className="ib-source-act">
            <button
              type="button"
              className="ib-source-open"
              data-inbox-open
              onClick={handleOpen}
            >
              打开完整对话 ›
            </button>
          </div>
        </div>
      ) : (
        <p className="ib-source-empty">暂无对话</p>
      )}
    </section>
  );
}

export default InboxSource;
