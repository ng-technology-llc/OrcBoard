import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import type { MarkdownProps } from './types';
import { loadMarkdownLibs, loadedMarkdownLibs, renderMarkdownSync, type MarkdownLibs } from './markdown-utils';

export * from './markdown-utils';

/**
 * 渲染 Markdown 正文。
 *
 * `marked` 与 `dompurify` 按需加载（#1244）：首屏不下载它们，第一次真的要渲染 Markdown 时才取。
 * 库还没到时不写 innerHTML，也就不会先闪一版纯文本再换成富文本；到了以后一次写入。
 * 库已经在（前面的画面或消息已经加载过）时，第一次渲染就是完整的正文，不多一次提交。
 */
export function Markdown({ text, className }: MarkdownProps): ReactElement {
  const [libs, setLibs] = useState<MarkdownLibs | null>(() => loadedMarkdownLibs());
  const containerRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let live = true;
    void loadMarkdownLibs().then((loaded) => {
      if (live) setLibs(loaded);
    });
    return () => {
      live = false;
    };
  }, []);

  const html = useMemo(() => (libs ? renderMarkdownSync(text, libs) : ''), [libs, text]);

  useLayoutEffect(() => {
    if (containerRef.current) {
      containerRef.current.innerHTML = html;
    }
  }, [html]);

  const combinedClass = className ? `md ${className}` : 'md';

  return <div ref={containerRef} className={combinedClass} />;
}

export default Markdown;
