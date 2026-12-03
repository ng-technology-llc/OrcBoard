/**
 * 「润色」开关（#1638）：记在本机，所有领队共用；别的标签页改了这里跟着变。
 * 聊天页宽屏和手机的发送框都用这一份（原来在工作台 Compose.tsx 里，手机那边只是页面里的一个状态，刷新就丢）。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useState } from 'react';
import { getTidyPref, setTidyPref } from '../../api/prefs';
import { STORAGE_KEYS } from '../../api/storage';

export function useTidyPref(): [boolean, (on: boolean) => void] {
  const [on, setOn] = useState<boolean>(() => getTidyPref());
  useEffect(() => {
    const onStorage = (e: StorageEvent) => {
      if (e.key === null || e.key === STORAGE_KEYS.TIDY_BEFORE_SEND) setOn(getTidyPref());
    };
    window.addEventListener('storage', onStorage);
    return () => window.removeEventListener('storage', onStorage);
  }, []);
  const set = useCallback((next: boolean) => {
    setTidyPref(next);
    setOn(next);
  }, []);
  return [on, set];
}
