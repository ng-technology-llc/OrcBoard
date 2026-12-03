import { useLayoutEffect, useEffect, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import type { MessageListProps, MessageItem } from './types';
import { Message } from './Message';
import { loadMarkdownLibs, loadedMarkdownLibs } from './markdown-utils';
import './messages.css';

export function MessageList({
  messages,
  storageKey,
  className,
  onAction,
  emptyText = '暂无消息',
  header,
  footer,
}: MessageListProps): ReactElement {
  // 正文要按 Markdown 排版（#1244 起库按需加载）：库没到时正文还没有高度，列表先不挂出，
  // 库到了再一次挂出。这样挂载那一刻内容就是最终高度，滚动位置能一次设对，不会先露出再跳版。
  const libsNeeded = messages.some((m: MessageItem) => m.text.length > 0);
  const [libsReady, setLibsReady] = useState<boolean>(() => loadedMarkdownLibs() !== null);
  useEffect(() => {
    if (!libsNeeded || libsReady) return undefined;
    let live = true;
    // 加载失败也放行：正文按空的画出来，总比整个列表不出现好
    const done = (): void => {
      if (live) setLibsReady(true);
    };
    void loadMarkdownLibs().then(done, done);
    return () => {
      live = false;
    };
  }, [libsNeeded, libsReady]);
  const listReady = !libsNeeded || libsReady;

  const containerRef = useRef<HTMLDivElement>(null);
  const isPinnedToBottomRef = useRef<boolean>(true);
  const prevScrollHeightRef = useRef<number>(0);
  const prevMessageCountRef = useRef<number>(messages.length);
  const prevClientHeightRef = useRef<number>(0);
  const observerRef = useRef<ResizeObserver | null>(null);

  // 监听滚动事件，判断是否处于底部，并在有 storageKey 时写入 sessionStorage
  const handleScroll = (): void => {
    const el = containerRef.current;
    if (!el) return;

    const distanceToBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    // 处于底部 40 像素以内视为停靠底部
    isPinnedToBottomRef.current = distanceToBottom <= 40;

    if (storageKey) {
      try {
        if (typeof sessionStorage !== 'undefined') {
          sessionStorage.setItem(storageKey, String(el.scrollTop));
        }
      } catch {
        // 存储限制静默忽略
      }
    }
  };

  // 初始化挂载：优先恢复 sessionStorage 中的滚动位置，未保存时默认滚到底部
  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    let restored = false;
    if (storageKey) {
      try {
        if (typeof sessionStorage !== 'undefined') {
          const saved = sessionStorage.getItem(storageKey);
          if (saved !== null) {
            const savedTop = Number(saved);
            if (!Number.isNaN(savedTop)) {
              el.scrollTop = savedTop;
              restored = true;
              const distanceToBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
              isPinnedToBottomRef.current = distanceToBottom <= 40;
            }
          }
        }
      } catch {
        // 存储限制静默忽略
      }
    }

    if (!restored) {
      el.scrollTop = el.scrollHeight;
      isPinnedToBottomRef.current = true;
    }

    prevScrollHeightRef.current = el.scrollHeight;
    prevClientHeightRef.current = el.clientHeight;
    prevMessageCountRef.current = messages.length;
  }, [storageKey, listReady]);

  // 内容变高（异步渲染的 Markdown、底部的工作行等）时，停在底部的继续贴底（#1244）。
  // 盯的是列表的每个直接子节点：内容变高必然带动它们的盒子变高。
  useLayoutEffect(() => {
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(() => {
      const el = containerRef.current;
      if (!el) return;
      // 列表自己的盒子变矮或变高（窗口高度变了）时，按变之前的高度看是不是停在底部：滚动事件落在内容还没排完的时候，
      // 停靠标记可能被记成「不在底部」，只认标记会让最新一条留在盒子外面（#1936）
      const before = prevClientHeightRef.current;
      prevClientHeightRef.current = el.clientHeight;
      if (before !== el.clientHeight && el.scrollHeight - el.scrollTop - before <= 40) {
        isPinnedToBottomRef.current = true;
      }
      if (isPinnedToBottomRef.current) {
        el.scrollTop = el.scrollHeight;
      }
    });
    observerRef.current = observer;
    return () => {
      observer.disconnect();
      observerRef.current = null;
    };
  }, []);
  useLayoutEffect(() => {
    const el = containerRef.current;
    const observer = observerRef.current;
    if (!el || !observer) return;
    // 列表自己的盒子也盯：窗口变矮（软键盘弹起、顶栏去掉后外壳高度变了）时盒子缩短、子节点不变，停在底部的也要跟着贴底（#1936）
    observer.observe(el);
    for (const child of Array.from(el.children)) observer.observe(child);
  });

  // 当消息列表发生变化（如轮询追加）时：
  // 若用户原本处于底部，则继续自动滚到底部保持可见；
  // 若用户已经上翻查看旧消息（isPinnedToBottom === false），则绝不抢夺滚动，位置分毫不动。
  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    prevMessageCountRef.current = messages.length;

    if (isPinnedToBottomRef.current) {
      el.scrollTop = el.scrollHeight;
    }

    prevScrollHeightRef.current = el.scrollHeight;
  }, [messages]);

  // 页面卸载前保存当前滚动条位置
  useEffect(() => {
    if (!storageKey) return;
    const savePosition = (): void => {
      const el = containerRef.current;
      if (!el) return;
      try {
        if (typeof sessionStorage !== 'undefined') {
          sessionStorage.setItem(storageKey, String(el.scrollTop));
        }
      } catch {
        // 存储限制静默忽略
      }
    };

    window.addEventListener('beforeunload', savePosition);
    return () => {
      savePosition();
      window.removeEventListener('beforeunload', savePosition);
    };
  }, [storageKey]);

  // 计算最后一条用户消息的下标（只有最后一条自己的话带颜色）
  let lastUserIndex = -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (msg && msg.sender === 'user' && !msg.isNewDivider) {
      lastUserIndex = i;
      break;
    }
  }

  if (!listReady) return <></>;

  const listClasses = ['message-list-container', className].filter(Boolean).join(' ');

  return (
    <div
      ref={containerRef}
      onScroll={handleScroll}
      className={listClasses}
      role="log"
      aria-live="polite"
      tabIndex={0}
      data-testid="message-list"
    >
      {header}
      {messages.length === 0 ? (
        <div className="message-empty" style={{ color: 'var(--ink-2, #4d4943)' }}>
          {emptyText}
        </div>
      ) : (
        messages.map((item: MessageItem, index: number) => {
          // 插在对话里的卡（#1197）：只画它自己的节点，不算一条消息、不带消息行的样子
          const slot = item.slot;
          if (slot !== undefined) {
            return (
              <div key={item.id} className="message-slot">
                {slot}
              </div>
            );
          }
          const isLastUser = item.sender === 'user' && index === lastUserIndex;
          return (
            <Message
              key={item.id}
              {...item}
              isLastUserMessage={item.isLastUserMessage ?? isLastUser}
              onAction={(act) => {
                if (onAction) {
                  onAction(item.id, act);
                }
              }}
            />
          );
        })
      )}
      {footer}
    </div>
  );
}

export default MessageList;
