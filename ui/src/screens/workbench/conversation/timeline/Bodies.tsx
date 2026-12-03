/**
 * 消息正文：你的话（引用在正文上方、图片路径换成一个计数标签）和领队的话（整理视图）。
 */

import { Text } from '../../../../parts/Text';
import { ownerWords } from './chat';
import { quoteSegments, shownWords } from '../quote/format';
import { ReplyView } from './ReplyView';

export interface OwnerBodyProps {
  text: string;
  images: number;
  /** 点已发消息里的引用：跳回被引用的原消息 */
  onJump: (quote: string, trigger: HTMLElement) => void;
}

export function OwnerBody({ text, images, onJump }: OwnerBodyProps) {
  const parts = quoteSegments(ownerWords(text));
  return (
    <div className="wbt-you">
      {parts.map((part, i) => {
        const shown = shownWords(part.words, i === 0 ? images : 0);
        const tag = i === 0 ? shown.image : '';
        return (
          <div key={`${i}-${part.quote}`} className="wbt-you-part">
            {part.quote ? (
              <button
                type="button"
                className="wbt-quoted"
                title={part.quote}
                onClick={(e) => onJump(part.quote, e.currentTarget)}
              >
                <span className="wbt-vh">引用：</span>
                <span className="wbt-quoted-text">
                  <Text>{part.quote}</Text>
                </span>
              </button>
            ) : null}
            {shown.body || tag ? (
              <p className="wbt-you-text">
                {tag ? <span className="wbt-image-tag">{tag}</span> : null}
                {tag && shown.body ? ' ' : null}
                <Text>{shown.body}</Text>
              </p>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}

export interface LeadBodyProps {
  id: string;
  text: string;
}

export function LeadBody({ id, text }: LeadBodyProps) {
  return <ReplyView id={id} text={text} />;
}
