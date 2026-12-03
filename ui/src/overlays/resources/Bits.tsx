/**
 * 存储清理画面的小部件：复选框（可点区域 44×44，支持半选）、状态词。
 * 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text。
 */

import { Text } from '../../parts/Text';

export type CheckState = boolean | 'mixed';

export interface CheckProps {
  state: CheckState;
  label: string;
  disabled?: boolean;
  onChange: () => void;
}

export function Check({ state, label, disabled = false, onChange }: CheckProps): React.JSX.Element {
  const aria = state === 'mixed' ? 'mixed' : state ? 'true' : 'false';
  return (
    <button
      type="button"
      role="checkbox"
      aria-checked={aria}
      aria-label={label}
      className="res-ck"
      disabled={disabled}
      onClick={onChange}
    >
      <span className="res-ck__box" aria-hidden="true">
        {state === 'mixed' ? '–' : state ? '✓' : ''}
      </span>
    </button>
  );
}

export type WordTone = 'doing' | 'green' | 'amber' | 'end';

const MARKS: Record<WordTone, string> = { doing: '✻', green: '✓', amber: '▲', end: '–' };

/** 状态词：记号和词之间写一个空格，文字内容就是「✓ 已清理」 */
export function Word({ tone, children }: { tone: WordTone; children: string }): React.JSX.Element {
  return (
    <span className={`res-word res-word--${tone}`}>
      <span aria-hidden="true">{MARKS[tone]}</span>
      {' '}
      <span>{children}</span>
    </span>
  );
}

export function Path({ text }: { text: string }): React.JSX.Element {
  return (
    <span className="res-path">
      <Text>{text}</Text>
    </span>
  );
}
