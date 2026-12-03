import React from 'react';
import { getStatusDescriptor, type StatusTone, type StatusDescriptor } from '../../model/status';
import './words.css';

export interface StatusWordProps {
  status?: string | StatusDescriptor;
  tone?: StatusTone;
  mark?: string;
  word?: string;
  offline?: boolean;
  className?: string;
  'data-stage'?: string;
  'data-testid'?: string;
}

export function StatusWord(props: StatusWordProps): React.JSX.Element {
  const {
    status,
    tone,
    mark,
    word,
    offline = false,
    className = '',
  } = props;
  let desc: StatusDescriptor = { tone: 'end', mark: '–', word: '' };

  if (typeof status === 'object' && status !== null) {
    desc = status;
  } else if (typeof status === 'string') {
    desc = getStatusDescriptor(status);
  } else if (tone && mark && word) {
    desc = { tone, mark, word };
  }

  const effectiveTone: StatusTone = offline ? 'end' : desc.tone;
  const effectiveMark: string = desc.mark;
  const effectiveWord: string = desc.word;

  const toneClass = offline ? 'sw-offline' : `sw-${effectiveTone}`;
  const fullClass = `sw ${toneClass} ${className}`.trim();
  const stageAttr = typeof status === 'string' ? status : (props['data-stage'] || undefined);

  return (
    <span
      className={fullClass}
      data-testid={props['data-testid'] || 'status-word'}
      data-tone={effectiveTone}
      data-stage={stageAttr}
    >
      <span className="sw-mark" aria-hidden="true">
        {effectiveMark}
      </span>
      {effectiveWord ? <span className="sw-text">{effectiveWord}</span> : null}
    </span>
  );
}
