import React, { useState, useEffect, useCallback, useRef, useMemo } from 'react';
import { useBoard } from '../../../api/board';
import {
  readProjectSortMode,
  writeProjectSortMode,
  readProjectOrder,
  writeProjectOrder,
  type ProjectSortMode,
} from '../../../api/storage';
import { Text } from '../../../parts/Text';

export interface ProjectOrderBlockProps {
  ws: string;
  disabled?: boolean;
  initialSortMode?: ProjectSortMode;
  initialOrder?: string[];
  items?: Array<{ id: string; title: string }>;
  onSortChange?: (mode: ProjectSortMode, order: string[]) => void;
}

export function ProjectOrderBlock({
  ws,
  disabled = false,
  initialSortMode,
  initialOrder,
  items,
  onSortChange,
}: ProjectOrderBlockProps): React.JSX.Element {
  const [sortMode, setSortMode] = useState<ProjectSortMode>(() => {
    if (initialSortMode) return initialSortMode;
    const stored = readProjectSortMode();
    return stored ?? 'activity';
  });

  const [order, setOrder] = useState<string[]>(() => {
    if (initialOrder) return initialOrder;
    const stored = readProjectOrder();
    if (stored && stored.length > 0) return stored;
    if (items && items.length > 0) return items.map((item) => item.id);
    return [ws];
  });

  const [draggedId, setDraggedId] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (items && items.length > 0) {
      setOrder((prev) => {
        const itemIds = items.map((i) => i.id);
        const existing = prev.filter((id) => itemIds.includes(id));
        const added = itemIds.filter((id) => !existing.includes(id));
        return [...existing, ...added];
      });
    }
  }, [items]);

  const handleModeChange = useCallback(
    (nextMode: ProjectSortMode): void => {
      if (disabled) return;
      setSortMode(nextMode);
      writeProjectSortMode(nextMode);
      if (nextMode === 'manual') {
        const currentStored = readProjectOrder();
        if (!currentStored || currentStored.length === 0) {
          writeProjectOrder(order);
        }
      }
      onSortChange?.(nextMode, order);
    },
    [disabled, order, onSortChange],
  );

  const moveDelta = useCallback(
    (id: string, delta: number): void => {
      if (disabled) return;
      setOrder((prev) => {
        const idx = prev.indexOf(id);
        if (idx < 0) return prev;
        const target = idx + delta;
        if (target < 0 || target >= prev.length) return prev;
        const next = [...prev];
        const item = next.splice(idx, 1)[0];
        if (item === undefined) return prev;
        next.splice(target, 0, item);
        writeProjectOrder(next);
        onSortChange?.(sortMode, next);
        return next;
      });
    },
    [disabled, sortMode, onSortChange],
  );

  const handleDragStart = useCallback(
    (e: React.DragEvent<HTMLElement>, id: string): void => {
      if (disabled) {
        e.preventDefault();
        return;
      }
      setDraggedId(id);
      e.dataTransfer.setData('text/plain', id);
      e.dataTransfer.effectAllowed = 'move';
    },
    [disabled],
  );

  const handleDragOver = useCallback(
    (e: React.DragEvent<HTMLElement>): void => {
      if (disabled) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
    },
    [disabled],
  );

  const handleDrop = useCallback(
    (e: React.DragEvent<HTMLElement>, targetId: string): void => {
      if (disabled) return;
      e.preventDefault();
      const sourceId = draggedId ?? e.dataTransfer.getData('text/plain');
      setDraggedId(null);
      if (!sourceId || sourceId === targetId) return;

      setOrder((prev) => {
        const fromIdx = prev.indexOf(sourceId);
        const toIdx = prev.indexOf(targetId);
        if (fromIdx < 0 || toIdx < 0) return prev;
        const next = [...prev];
        const item = next.splice(fromIdx, 1)[0];
        if (item === undefined) return prev;
        next.splice(toIdx, 0, item);
        writeProjectOrder(next);
        onSortChange?.(sortMode, next);
        return next;
      });
    },
    [disabled, draggedId, sortMode, onSortChange],
  );

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>): void => {
      if (e.key === 'Escape') {
        setDraggedId(null);
        if (containerRef.current) {
          containerRef.current.focus();
        }
      }
    },
    [],
  );

  const displayList = items
    ? order
        .map((id) => items.find((it) => it.id === id))
        .filter((it): it is { id: string; title: string } => it !== undefined)
    : [];

  return (
    <div
      ref={containerRef}
      className="art-head"
      tabIndex={-1}
      onKeyDown={handleKeyDown}
      style={{ outline: 'none' }}
    >
      <div className="head-sort" role="region" aria-label="排序控制">
        <span className="sort-toggle meta">
          排序：
          <button
            type="button"
            className={`sort-opt${sortMode === 'activity' ? ' on' : ''}`}
            data-sort="activity"
            aria-pressed={sortMode === 'activity'}
            disabled={disabled}
            onClick={() => handleModeChange('activity')}
            style={{
              background: 'transparent',
              border: 'none',
              padding: '0 4px',
              cursor: disabled ? 'not-allowed' : 'pointer',
              color: 'inherit',
              fontWeight: sortMode === 'activity' ? 'bold' : 'normal',
            }}
          >
            {sortMode === 'activity' ? <b>最近活动</b> : '最近活动'}
          </button>
          {' · '}
          <button
            type="button"
            className={`sort-opt${sortMode === 'manual' ? ' on' : ''}`}
            data-sort="manual"
            aria-pressed={sortMode === 'manual'}
            disabled={disabled}
            onClick={() => handleModeChange('manual')}
            style={{
              background: 'transparent',
              border: 'none',
              padding: '0 4px',
              cursor: disabled ? 'not-allowed' : 'pointer',
              color: 'inherit',
              fontWeight: sortMode === 'manual' ? 'bold' : 'normal',
            }}
          >
            {sortMode === 'manual' ? <b>手动</b> : '手动'}
          </button>
        </span>
      </div>

      {sortMode === 'manual' && displayList.length > 0 && (
        <ul
          className="manual-order-list"
          style={{ listStyle: 'none', margin: '8px 0 0 0', padding: 0 }}
        >
          {displayList.map((item, idx) => (
            <li
              key={item.id}
              className="manual-order-item"
              onDragOver={handleDragOver}
              onDrop={(e) => handleDrop(e, item.id)}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: '8px',
                padding: '4px 0',
              }}
            >
              <span className="manual-tools">
                <span
                  className="drag-handle"
                  draggable={!disabled}
                  data-drag-id={item.id}
                  title="拖动排序"
                  aria-label="拖动排序"
                  tabIndex={disabled ? -1 : 0}
                  role="button"
                  onDragStart={(e) => handleDragStart(e, item.id)}
                  style={{
                    cursor: disabled ? 'not-allowed' : 'grab',
                    userSelect: 'none',
                    padding: '0 4px',
                  }}
                >
                  ⋮⋮
                </span>
                <button
                  type="button"
                  className="btn-move up"
                  data-move-up={item.id}
                  title="上移"
                  aria-label="上移"
                  disabled={disabled || idx === 0}
                  onClick={() => moveDelta(item.id, -1)}
                  style={{
                    background: 'transparent',
                    border: '1px solid currentColor',
                    borderRadius: '4px',
                    padding: '2px 6px',
                    cursor: disabled || idx === 0 ? 'not-allowed' : 'pointer',
                  }}
                >
                  上移
                </button>
                <button
                  type="button"
                  className="btn-move down"
                  data-move-down={item.id}
                  title="下移"
                  aria-label="下移"
                  disabled={disabled || idx === displayList.length - 1}
                  onClick={() => moveDelta(item.id, 1)}
                  style={{
                    background: 'transparent',
                    border: '1px solid currentColor',
                    borderRadius: '4px',
                    padding: '2px 6px',
                    cursor:
                      disabled || idx === displayList.length - 1
                        ? 'not-allowed'
                        : 'pointer',
                  }}
                >
                  下移
                </button>
              </span>
              <Text className="item-title">{item.title}</Text>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

export default function Block(props: {
  ws: string;
  disabled?: boolean;
}): React.JSX.Element {
  const { data, isDisconnected } = useBoard();
  const projects = data?.board?.projects;
  const items = useMemo(() => {
    if (!projects || projects.length === 0) return undefined;
    return projects.map((p) => ({
      id: p.id,
      title: p.name || p.label || p.id,
    }));
  }, [projects]);

  return (
    <ProjectOrderBlock
      ws={props.ws}
      disabled={props.disabled ?? isDisconnected}
      items={items}
    />
  );
}
