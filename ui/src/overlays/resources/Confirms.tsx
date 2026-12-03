/**
 * 原位确认：单项（在被点的行下方）。一次清一整区的批量确认已去掉（#2026：安全的项由看板自己清）。
 * 确认一展开，焦点移到确认按钮、整块滚进可见范围；Esc 和「取消」收起并把焦点还给触发它的按钮。
 * 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text。
 */

import { useEffect, useRef } from 'react';
import { Text } from '../../parts/Text';
import { oneLabel, oneNote, type ResItem } from './resourcesModel';
import { useView } from './viewContext';

/** 焦点移到确认按钮，整块滚进可见范围（滚动区不含底部操作条，所以不会被它挡住） */
function useFocusOnMount(): {
  block: React.RefObject<HTMLDivElement | null>;
  yes: React.RefObject<HTMLButtonElement | null>;
} {
  const block = useRef<HTMLDivElement | null>(null);
  const yes = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    yes.current?.focus({ preventScroll: true });
    block.current?.scrollIntoView({ block: 'nearest' });
  }, []);
  return { block, yes };
}

export function OneConfirm({ item }: { item: ResItem }): React.JSX.Element {
  const view = useView();
  const { block, yes } = useFocusOnMount();
  const closing = oneLabel(item) === '关闭窗口';
  return (
    <div className="res-confirm" ref={block} role="group" aria-label={`确认${closing ? '关闭' : '清理'}`}>
      <p className="res-confirm__head">
        <Text>{closing ? '关闭' : '清理'}</Text> <Text>{item.name}</Text>
      </p>
      <p className="res-note">
        <Text>{oneNote(item)}</Text>
      </p>
      {item.reason && (
        <p className="res-note">
          <Text>{item.reason}</Text>
        </p>
      )}
      {item.commits.length > 0 && (
        <>
          <p className="res-note">将丢失这些提交：</p>
          <ul className="res-sublist">
            {item.commits.map((title, i) => (
              <li key={`${i}-${title}`}>
                <Text>{title}</Text>
              </li>
            ))}
          </ul>
        </>
      )}
      {item.ignored.length > 0 && (
        <>
          <p className="res-note">将丢失：</p>
          <ul className="res-sublist">
            {item.ignored.map((path) => (
              <li key={path}>
                <Text>{path}</Text>
              </li>
            ))}
          </ul>
        </>
      )}
      <div className="res-btns">
        <button type="button" className="res-btn res-btn--main" ref={yes} disabled={view.blocked || view.locked} onClick={view.runConfirm}>
          {closing ? '确认关闭' : '确认清理'}
        </button>
        <button type="button" className="res-btn" onClick={view.cancelConfirm}>
          取消
        </button>
      </div>
    </div>
  );
}
