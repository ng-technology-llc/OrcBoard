import { useState, useCallback, useEffect } from 'react';
import { readLeadThreadOpenMap, writeLeadThreadOpen } from '../../api/storage';

function resolveStorageTarget(
  screenIdOrKey: string,
  rowIdOrDefaultOpen?: string | boolean,
): { fullKey: string; initialDefault: boolean } {
  if (typeof rowIdOrDefaultOpen === 'string') {
    return {
      fullKey: `${screenIdOrKey}:${rowIdOrDefaultOpen}`,
      initialDefault: false,
    };
  }
  const isDefaultOpen = typeof rowIdOrDefaultOpen === 'boolean' ? rowIdOrDefaultOpen : false;
  const fullKey = screenIdOrKey.includes(':') ? screenIdOrKey : `default:${screenIdOrKey}`;
  return {
    fullKey,
    initialDefault: isDefaultOpen,
  };
}

/**
 * 清单展开状态持久化 Hook
 * 按画面和行 id（或复合 key）存入浏览器存储，刷新后保留
 */
export function useFold(
  screenIdOrKey: string,
  rowIdOrDefaultOpen?: string | boolean,
  defaultOpen?: boolean,
): [boolean, () => void, (open: boolean) => void] & {
  isOpen: boolean;
  toggle: () => void;
  setIsOpen: (open: boolean) => void;
} {
  const { fullKey, initialDefault } = resolveStorageTarget(screenIdOrKey, rowIdOrDefaultOpen);
  const effectiveDefault = typeof defaultOpen === 'boolean' ? defaultOpen : initialDefault;

  const [isOpen, setOpenState] = useState<boolean>(() => {
    const map = readLeadThreadOpenMap();
    if (Object.prototype.hasOwnProperty.call(map, fullKey)) {
      return Boolean(map[fullKey]);
    }
    return effectiveDefault;
  });

  useEffect(() => {
    const map = readLeadThreadOpenMap();
    if (Object.prototype.hasOwnProperty.call(map, fullKey)) {
      setOpenState(Boolean(map[fullKey]));
    }
  }, [fullKey]);

  const setIsOpen = useCallback(
    (next: boolean) => {
      setOpenState(next);
      writeLeadThreadOpen(fullKey, next);
    },
    [fullKey],
  );

  const toggle = useCallback(() => {
    setOpenState((prev) => {
      const next = !prev;
      writeLeadThreadOpen(fullKey, next);
      return next;
    });
  }, [fullKey]);

  const tuple: [boolean, () => void, (open: boolean) => void] = [isOpen, toggle, setIsOpen];
  return Object.assign(tuple, {
    isOpen,
    toggle,
    setIsOpen,
  });
}
