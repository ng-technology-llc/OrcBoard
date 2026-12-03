/**
 * 答题卡用的几个 22 线条图标（#1637）：自行填写框左边的「＋」、卡底的「⋯」。
 * 只是样子，aria-hidden；按钮的名字由 MenuButton 的 aria-label 给。
 */

import type { ReactElement } from 'react';

export function PlusIcon(): ReactElement {
  return (
    <svg viewBox="0 0 22 22" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
      <path d="M11 4v14M4 11h14" strokeLinecap="round" />
    </svg>
  );
}

export function MoreIcon(): ReactElement {
  return (
    <svg viewBox="0 0 22 22" fill="currentColor" aria-hidden="true">
      <circle cx="5" cy="11" r="1.6" />
      <circle cx="11" cy="11" r="1.6" />
      <circle cx="17" cy="11" r="1.6" />
    </svg>
  );
}
