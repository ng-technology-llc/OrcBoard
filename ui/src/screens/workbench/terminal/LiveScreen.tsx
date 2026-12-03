import React, { useRef, useEffect, useMemo } from 'react';
import './terminal-dialog.css';

export interface LiveScreenProps {
  pane: string;
  text: string;
  isWorking?: boolean;
}

export function LiveScreen({
  pane,
  text,
  isWorking = true,
}: LiveScreenProps): React.JSX.Element {
  const scrollRef = useRef<HTMLPreElement | null>(null);

  const displayLines = useMemo(() => {
    if (!text) return '';
    const lines = text.split('\n');
    if (lines.length <= 12) {
      return text;
    }
    return lines.slice(-12).join('\n');
  }, [text]);

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [displayLines]);

  return (
    <div
      className="terminal-live-container"
      data-testid="terminal-live-container"
      role="region"
      aria-label="领队终端实时输出"
    >
      {isWorking && (
        <div className="terminal-live-status lp-activity" data-testid="live-status">
          <span className="mk-ast" aria-hidden="true">
            ✻
          </span>
          <span className="lp-activity-k">领队工作中</span>
        </div>
      )}
      <pre
        ref={scrollRef}
        className="terminal-live-scroll lead-live"
        data-lead-live={pane}
        data-testid="terminal-live-scroll"
        tabIndex={0}
      >
        <code>{displayLines}</code>
      </pre>
    </div>
  );
}
