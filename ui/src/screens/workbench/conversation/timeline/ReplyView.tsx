/**
 * 领队回复的整理视图：标签、结论、要点（子要点单行省略）、事实、待回答的问题，下面是「查看原文」。
 * 没有固定格式要点的回复直接完整显示 Markdown，不出现「查看原文」。
 * 展开原文的状态按消息记在内存里，看板重画也不丢。
 * live（领队「正在写」的气泡，#2592）：「查看原文 ▸」照画、同样大小，但停用、不展开——气泡和换下它的正式消息 id 不同，在气泡上展开的状态换下时会丢。
 */

import { useState } from 'react';
import { Markdown } from '../../../../parts/messages';
import { Text } from '../../../../parts/Text';
import { plainText, replyShape } from './replyShape';
import type { ReplyShape } from './replyShape';

const expandedKeys = new Set<string>();

export interface ReplyViewProps {
  /** 这条消息的稳定编号，展开状态按它记 */
  id: string;
  text: string;
  /** 还在写（#2592）：「查看原文 ▸」停用 */
  live?: boolean;
}

function Summary({ shape }: { shape: ReplyShape }) {
  return (
    <div className="wbt-summary">
      {shape.conclusion ? <Markdown text={shape.conclusion} className="wbt-conclusion" /> : null}
      {shape.points.length > 0 ? (
        <ul className="wbt-points">
          {shape.points.map((point, index) => {
            const next = shape.points[index + 1];
            const children = shape.nested.filter((n) => n.index > point.line && (!next || n.index < next.line));
            return (
              <li key={point.line} className="wbt-point">
                {point.heading ? (
                  <strong>
                    <Text>{point.heading}</Text>
                  </strong>
                ) : null}
                {point.body ? <Markdown text={point.body} className="wbt-inline" /> : null}
                {children.length > 0 ? (
                  <ul className="wbt-subpoints">
                    {children.map((child) => (
                      <li key={child.index}>
                        <Text className="wbt-subpoint">{plainText(child.text)}</Text>
                      </li>
                    ))}
                  </ul>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
      {shape.facts.length > 0 ? (
        <dl className="wbt-facts">
          {shape.facts.map((fact) => (
            <div key={fact.label} className="wbt-fact">
              <dt>
                <Text>{`${fact.label}：`}</Text>
              </dt>
              <dd>
                <Markdown text={fact.value} className="wbt-inline" />
              </dd>
            </div>
          ))}
        </dl>
      ) : null}
      {shape.pending ? <Markdown text={shape.pending} className="wbt-pending" /> : null}
    </div>
  );
}

export function ReplyView({ id, text, live = false }: ReplyViewProps) {
  const shape = replyShape(text);
  const [expanded, setOpen] = useState(() => expandedKeys.has(id));
  const open = expanded && !live;

  const toggle = () => {
    if (live) return;
    const next = !open;
    if (next) expandedKeys.add(id);
    else expandedKeys.delete(id);
    setOpen(next);
  };

  return (
    <div className="wbt-reply">
      {shape.tag ? (
        <span className="wbt-tag">
          <Text>{shape.tag}</Text>
        </span>
      ) : null}
      {shape.plainReply ? (
        <Markdown text={text} />
      ) : (
        <>
          {open ? <Markdown text={text} /> : <Summary shape={shape} />}
          <button type="button" className="wbt-more" aria-expanded={open} disabled={live} onClick={toggle}>
            {open ? '收起原文 ▾' : '查看原文 ▸'}
          </button>
        </>
      )}
    </div>
  );
}

export default ReplyView;
