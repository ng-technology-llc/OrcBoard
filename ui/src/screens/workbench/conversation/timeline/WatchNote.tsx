/**
 * 值守程序提醒（#1647）：对话里居中一行「值守程序提醒 · 时刻」，点了在原位展开原文，再点收起。
 * 展开与否只在这一次打开页面里记着，刷新后回到收起。
 */

import { useState } from 'react';
import { Text } from '../../../../parts/Text';

export interface WatchNoteProps {
  text: string;
  /** 和消息时间同一种写法；空串表示时刻不明，只写「值守程序提醒」 */
  time: string;
}

export function WatchNote({ text, time }: WatchNoteProps) {
  const [open, setOpen] = useState(false);
  const label = time ? `值守程序提醒 · ${time}` : '值守程序提醒';
  return (
    <div className="wbt-watch" data-testid="watch-note">
      <button type="button" className="wbt-watch-toggle" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        <Text>{label}</Text>
      </button>
      {open ? (
        <p className="wbt-watch-text">
          <Text>{text.trim()}</Text>
        </p>
      ) : null}
    </div>
  );
}
