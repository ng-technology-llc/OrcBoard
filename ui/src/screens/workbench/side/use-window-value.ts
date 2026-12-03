import { useEffect, useState } from 'react';

/**
 * 跟着窗口大小变的一个值（高屏、窄屏这类判断）：先按当前窗口读一次，窗口 resize 时重读。
 * 右栏几处共用这一份，免得各写一遍监听（工作台首屏 #1298 的余量）。
 */
export function useWindowValue<T>(read: () => T): T {
  const [value, setValue] = useState<T>(read);
  useEffect(() => {
    const onResize = (): void => setValue(read);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [read]);
  return value;
}

/** 高屏（高度不小于 1400）：多列几条 */
export function tallScreen(): boolean {
  return typeof window !== 'undefined' && window.innerHeight >= 1400;
}
