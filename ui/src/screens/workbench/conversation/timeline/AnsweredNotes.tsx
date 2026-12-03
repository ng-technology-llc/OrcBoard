/**
 * 已回答过的问题的原话：领队有记录时，对话上方一个「查看原话 ▸」，点开在原位列出每个问题和你的回答，按钮变「收起原文 ▾」。
 */

import { useState } from 'react';
import { Text } from '../../../../parts/Text';

export interface AnsweredNote {
  question: string;
  answer: string;
}

export function AnsweredNotes({ notes }: { notes: readonly AnsweredNote[] }) {
  const [open, setOpen] = useState(false);
  if (notes.length === 0) return null;
  return (
    <div className="wbt-notes">
      <button type="button" className="wbt-fold" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        {open ? '收起原文 ▾' : '查看原话 ▸'}
      </button>
      {open ? (
        <ul className="wbt-notes-list">
          {notes.map((note, i) => (
            <li key={`${i}-${note.question}`}>
              <Text className="wbt-note-q">{note.question}</Text>
              <Text as="div" className="wbt-note-a">
                {note.answer}
              </Text>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
