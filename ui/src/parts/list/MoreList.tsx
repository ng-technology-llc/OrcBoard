import React from 'react';
import type { MoreListProps } from './types';

export function MoreList({
  id,
  count,
  isExpanded,
  onToggle,
  className = '',
}: MoreListProps): React.JSX.Element | null {
  if (count <= 0) {
    return null;
  }

  return (
    <button
      type="button"
      id={id}
      className={`grouped-list__more-btn ${className}`}
      onClick={onToggle}
      onKeyDown={(e) => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          onToggle();
        }
      }}
      aria-expanded={isExpanded}
    >
      {isExpanded ? '收起 ▾' : `其余 ${count} 项 ▸`}
    </button>
  );
}

export default MoreList;
