import React from 'react';
import { Text } from '../Text';
import type { FoldRowProps } from './types';

export function FoldRow({
  id,
  title,
  mark,
  count,
  onExpand,
  summary,
  className = '',
}: FoldRowProps): React.JSX.Element | null {
  // 依据 B-part-counts-9502：条目数为 0 时不呈现折叠条
  if (count <= 0) {
    return null;
  }

  const titleString = typeof title === 'string' ? title : '';

  return (
    <button
      type="button"
      id={id}
      className={`grouped-list__fold-row ${className}`}
      onClick={onExpand}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onExpand();
        }
      }}
      aria-expanded={false}
      aria-label={`展开 ${titleString}，共 ${count} 项`}
    >
      {summary ? (
        summary
      ) : (
        <>
          {mark && <span className="grouped-list__group-mark">{mark}</span>}
          <Text className="grouped-list__group-title">{title}</Text>
          <span className="grouped-list__count-badge">{count} 项</span>
          <span className="grouped-list__fold-arrow" aria-hidden="true">
            ▸
          </span>
        </>
      )}
    </button>
  );
}

export default FoldRow;
