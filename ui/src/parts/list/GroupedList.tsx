import React from 'react';
import type { ReactNode } from 'react';
import { Text } from '../Text';
import { useFold } from './useFold';
import { MoreList } from './MoreList';
import { Row } from './Row';
import type { GroupedListProps, ListGroup } from './types';
import './list.css';

function isObjectRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null && !Array.isArray(val);
}

function extractReactNode(val: unknown): ReactNode | undefined {
  if (typeof val === 'string' || typeof val === 'number') {
    return val;
  }
  if (React.isValidElement(val)) {
    return val;
  }
  return undefined;
}

function extractString(val: unknown): string | undefined {
  if (typeof val === 'string') {
    return val;
  }
  return undefined;
}

interface InternalGroupProps<T> {
  group: ListGroup<T>;
  joinedGroups?: ListGroup<T>[];
  isJoined?: boolean;
  screenId?: string;
  renderItem?: (item: T, index: number, group: ListGroup<T>) => ReactNode;
}

function GroupItem<T>({
  group,
  joinedGroups,
  isJoined = false,
  screenId,
  renderItem,
}: InternalGroupProps<T>): React.JSX.Element | null {
  const effectiveScreen = screenId ?? 'grouped-list';
  const fold = useFold(effectiveScreen, group.id, group.defaultOpen ?? false);
  const excessFold = useFold(effectiveScreen, `${group.id}:excess`, false);

  const itemCount = group.items.length;
  const joined = joinedGroups ?? [];
  const hasJoined = joined.length > 0;

  // 依据 B-part-counts-9502：条目数为 0 时，若收起则折叠条不呈现
  if (itemCount === 0 && !fold.isOpen && !hasJoined) {
    return null;
  }

  const toggleGroupFold = fold.toggle;
  const titleString = typeof group.title === 'string' ? group.title : '';

  const hasExcess = typeof group.maxVisible === 'number' && itemCount > group.maxVisible;
  const itemsToRender = hasExcess && !excessFold.isOpen ? group.items.slice(0, group.maxVisible) : group.items;

  const foldedSummaryContent =
    typeof group.foldedSummary === 'function'
      ? group.foldedSummary(itemCount)
      : group.foldedSummary;

  const renderGroupItems = () =>
    itemsToRender.map((item, index) => {
      if (group.renderItem) {
        return (
          <React.Fragment key={index}>
            {group.renderItem(item, index)}
          </React.Fragment>
        );
      }
      if (renderItem) {
        return (
          <React.Fragment key={index}>
            {renderItem(item, index, group)}
          </React.Fragment>
        );
      }
      if (isObjectRecord(item)) {
        const itemTitle = extractReactNode(item.title) ?? String(index + 1);
        const itemId = extractString(item.id);
        const itemSub = extractReactNode(item.sub);
        const itemMark = extractReactNode(item.mark);
        const itemStatus = extractReactNode(item.status);
        const itemDetails = extractReactNode(item.details);
        return (
          <Row
            key={itemId ?? index}
            screenId={screenId}
            id={itemId}
            title={itemTitle}
            sub={itemSub}
            mark={itemMark}
            status={itemStatus}
            details={itemDetails}
          />
        );
      }
      return (
        <Row
          key={index}
          screenId={screenId}
          title={String(item)}
        />
      );
    });

  const renderJoinedGroups = () =>
    joined.map((child) => (
      <GroupItem
        key={child.id}
        group={child}
        isJoined
        screenId={screenId}
        renderItem={renderItem}
      />
    ));

  return (
    <div
      className={`grouped-list__group ${isJoined ? 'grouped-list__group--joined ' : ''}${
        fold.isOpen ? 'grouped-list__group--expanded' : 'grouped-list__group--folded'
      }`}
      data-group-id={group.id}
    >
      <div className="grouped-list__group-header-wrap">
        <button
          type="button"
          id={`group-toggle-${group.id}`}
          className={fold.isOpen ? 'grouped-list__group-header' : 'grouped-list__fold-row'}
          onClick={toggleGroupFold}
          onKeyDown={(e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              toggleGroupFold();
            }
          }}
          aria-expanded={fold.isOpen}
          aria-label={
            fold.isOpen ? `收起 ${titleString}` : `展开 ${titleString}，共 ${itemCount} 项`
          }
        >
          {fold.isOpen ? (
            <>
              <span>
                {group.mark && <span className="grouped-list__group-mark">{group.mark}</span>}
                <Text className="grouped-list__group-title">{group.title}</Text>
              </span>
              <span className="grouped-list__fold-arrow" aria-hidden="true">
                ▾
              </span>
            </>
          ) : foldedSummaryContent ? (
            foldedSummaryContent
          ) : (
            <>
              {group.mark && <span className="grouped-list__group-mark">{group.mark}</span>}
              <Text className="grouped-list__group-title">{group.title}</Text>
              <span className="grouped-list__count-badge">{itemCount} 项</span>
              <span className="grouped-list__fold-arrow" aria-hidden="true">
                ▸
              </span>
            </>
          )}
        </button>
      </div>

      {fold.isOpen && (
        <>
          <div className="grouped-list__items">
            {renderGroupItems()}
            {hasJoined && hasExcess && group.maxVisible !== undefined && (
              <MoreList
                id={`group-more-${group.id}`}
                count={itemCount - group.maxVisible}
                isExpanded={excessFold.isOpen}
                onToggle={excessFold.toggle}
              />
            )}
            {hasJoined && renderJoinedGroups()}
          </div>

          {!hasJoined && hasExcess && group.maxVisible !== undefined && (
            <MoreList
              id={`group-more-${group.id}`}
              count={itemCount - group.maxVisible}
              isExpanded={excessFold.isOpen}
              onToggle={excessFold.toggle}
            />
          )}
        </>
      )}

      {!fold.isOpen && hasJoined && (
        <div className="grouped-list__items">{renderJoinedGroups()}</div>
      )}
    </div>
  );
}

export function GroupedList<T = unknown>({
  screenId,
  sectionTitle,
  groups,
  empty,
  renderItem,
  joinFolded = false,
  className = '',
}: GroupedListProps<T>): React.JSX.Element {
  const totalItems = groups.reduce((sum, g) => sum + g.items.length, 0);

  if (groups.length === 0 || totalItems === 0) {
    return (
      <div className={`grouped-list grouped-list--empty ${className}`}>
        {sectionTitle && (
          <h2 className="grouped-list__section-title">
            <Text>{sectionTitle}</Text>
          </h2>
        )}
        <div className="grouped-list__empty" data-testid="grouped-list-empty">
          {empty}
        </div>
      </div>
    );
  }

  const renderGroups = () => {
    if (!joinFolded) {
      return groups.map((group) => (
        <GroupItem
          key={group.id}
          group={group}
          screenId={screenId}
          renderItem={renderItem}
        />
      ));
    }

    const buckets: Array<{ host: ListGroup<T>; joined: ListGroup<T>[] }> = [];
    for (const group of groups) {
      const prev = buckets[buckets.length - 1];
      if (!group.defaultOpen && prev) {
        if (group.items.length > 0) {
          prev.joined.push(group);
        }
      } else if (group.items.length > 0 || group.defaultOpen) {
        buckets.push({ host: group, joined: [] });
      }
    }

    return buckets.map((bucket) => (
      <GroupItem
        key={bucket.host.id}
        group={bucket.host}
        joinedGroups={bucket.joined}
        screenId={screenId}
        renderItem={renderItem}
      />
    ));
  };

  return (
    <div className={`grouped-list ${className}`}>
      {sectionTitle && (
        <h2 className="grouped-list__section-title">
          <Text>{sectionTitle}</Text>
        </h2>
      )}
      <div className="grouped-list__groups">{renderGroups()}</div>
    </div>
  );
}

export default GroupedList;
