/**
 * 浮动圆按钮（#1631，docs/design/rules.md「部件」）：44×44、白底、--shadow-float，只放 22 的线条图标。
 *
 * 按钮里只有图标，没有 aria-label 读屏就读不出它是做什么的，所以 aria-label 在类型上必填
 * （CircleButton-1631.test-d.ts 证明不给就编译不过）。样式在 styles/surfaces.css 的 .circle-btn。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import type { ButtonHTMLAttributes, ReactNode, Ref } from 'react';

export type CircleButtonProps = Omit<
  ButtonHTMLAttributes<HTMLButtonElement>,
  'aria-label' | 'children'
> & {
  /** 读屏读出的名字，必填：按钮上没有字 */
  'aria-label': string;
  /** 图标（22×22 的线条 SVG） */
  children: ReactNode;
  ref?: Ref<HTMLButtonElement>;
};

export function CircleButton({
  className,
  type = 'button',
  children,
  ...rest
}: CircleButtonProps) {
  return (
    <button
      {...rest}
      type={type}
      className={className ? `circle-btn ${className}` : 'circle-btn'}
    >
      {children}
    </button>
  );
}
