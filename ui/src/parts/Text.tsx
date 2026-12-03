import type { ElementType, ReactNode } from 'react';
import { spaceText } from '../model/text';

export interface TextProps {
  children?: ReactNode;
  className?: string;
  as?: ElementType;
}

/**
 * 显示后台给的字符串的唯一入口，内部调用 spaceText
 */
export function Text({ children, className, as: Component = 'span' }: TextProps) {
  if (children == null) return null;
  if (typeof children === 'string' || typeof children === 'number') {
    return <Component className={className}>{spaceText(String(children))}</Component>;
  }
  return <Component className={className}>{children}</Component>;
}

export default Text;
