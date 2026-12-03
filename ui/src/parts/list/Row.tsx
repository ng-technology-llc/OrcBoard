import React, { useCallback, useId } from 'react';
import type { KeyboardEvent } from 'react';
import { Text } from '../Text';
import { useFold } from './useFold';
import type { RowProps } from './types';

export function Row({
  id,
  screenId,
  title,
  sub,
  mark,
  status,
  action,
  details,
  children,
  isExpandable,
  defaultExpanded = false,
  expanded,
  onToggle,
  className = '',
}: RowProps): React.JSX.Element {
  const generatedId = useId();
  const rowId = id ?? generatedId;
  const effectiveScreen = screenId ?? 'row';

  const fold = useFold(effectiveScreen, rowId, defaultExpanded);

  const hasDetails = Boolean(details || children);
  const canExpand = isExpandable ?? hasDetails;
  const isControlled = typeof expanded === 'boolean';
  const isOpen = isControlled ? expanded : fold.isOpen;

  const handleToggle = useCallback(() => {
    if (!canExpand) return;
    const next = !isOpen;
    if (!isControlled) {
      fold.setIsOpen(next);
    }
    if (onToggle) {
      onToggle(next);
    }
  }, [canExpand, isOpen, isControlled, fold, onToggle]);

  const handleKeyDown = useCallback(
    (e: KeyboardEvent<HTMLElement>) => {
      if (!canExpand) return;
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        handleToggle();
      }
    },
    [canExpand, handleToggle],
  );

  const detailsContent = details ?? children;
  const detailsId = `row-details-${rowId}`;

  return (
    <div
      className={`list-row ${canExpand ? 'list-row--expandable' : ''} ${isOpen ? 'list-row--open' : ''} ${className}`}
      data-row-id={rowId}
    >
      <div
        className="list-row__header"
        role={canExpand ? 'button' : undefined}
        tabIndex={canExpand ? 0 : undefined}
        aria-expanded={canExpand ? isOpen : undefined}
        aria-controls={canExpand && hasDetails ? detailsId : undefined}
        onClick={canExpand ? handleToggle : undefined}
        onKeyDown={canExpand ? handleKeyDown : undefined}
      >
        <div className="list-row__main">
          <div className="list-row__title-line">
            {canExpand && (
              <span className="list-row__indicator" aria-hidden="true">
                {isOpen ? '▾' : '▸'}
              </span>
            )}
            {mark && <span className="list-row__mark">{mark}</span>}
            <Text className="list-row__title">{title}</Text>
            {status && <Text className="list-row__status">{status}</Text>}
          </div>
          {sub && <div className="list-row__sub">{sub}</div>}
        </div>
        {action && (
          <div
            className="list-row__action"
            onClick={(e) => e.stopPropagation()}
            onKeyDown={(e) => e.stopPropagation()}
          >
            {action}
          </div>
        )}
      </div>
      {canExpand && isOpen && hasDetails && (
        <div id={detailsId} className="list-row__details">
          {detailsContent}
        </div>
      )}
    </div>
  );
}

export default Row;
