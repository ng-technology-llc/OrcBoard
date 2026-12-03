/**
 * 底部操作条：贴着对话框底边，按顺序只显示一种——
 * 等待上一次检查、清理中（进度、路径、停止）、勾选后的确认、已选（取消选择、清理选中的 N 项）、清完的汇总。
 * 「已选 N 项」和同一句里的其余文字写在同一个元素里。
 * 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text。
 */

import { useEffect, useRef } from 'react';
import { Text } from '../../parts/Text';
import { Word } from './Bits';
import { isStopped, pickText } from './resourcesModel';
import { useView } from './viewContext';

/** 确认按钮：出现时焦点移到它上面（只移一次） */
function YesButton({ label, disabled, onClick }: { label: string; disabled: boolean; onClick: () => void }): React.JSX.Element {
  const ref = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    ref.current?.focus({ preventScroll: true });
  }, []);
  return (
    <button type="button" className="res-btn res-btn--main" ref={ref} disabled={disabled} onClick={onClick}>
      {label}
    </button>
  );
}

function Shell({ children, error }: { children: React.ReactNode; error: string | null }): React.JSX.Element {
  return (
    <div className="res-bar" data-res-bar>
      {children}
      {error && (
        <p className="res-note res-error" role="alert">
          <Text>{error}</Text>
        </p>
      )}
    </div>
  );
}

export function BottomBar(): React.JSX.Element | null {
  const view = useView();
  const { panel, picked } = view;
  const data = panel.data;
  const clean = data?.clean ?? null;
  const error = panel.cleanError ?? panel.stopError;

  if (data?.state === 'waiting') {
    return (
      <Shell error={error}>
        <p className="res-bar__row" role="status">
          <span className="res-bar__t">
            <Word tone="doing">正在等待上一次检查结束</Word>
          </span>
        </p>
      </Shell>
    );
  }

  if (data?.state === 'cleaning' && clean) {
    const total = clean.ids.length;
    const at = clean.ids.findIndex((e) => e.id === clean.current);
    const item = data.items.find((i) => i.id === clean.current);
    const name = item?.name || clean.ids[at]?.name || clean.current;
    return (
      <Shell error={error}>
        <div className="res-bar__row">
          <span className="res-bar__t">
            {`已选 ${total} 项 · `}
            <Word tone="doing">正在清理</Word>
            {at >= 0 ? ` · 第 ${at + 1} 项，共 ${total} 项 · ` : ` · 共 ${total} 项`}
            {at >= 0 && <span className="res-path"><Text>{name}</Text></span>}
          </span>
          <button type="button" className="res-btn" disabled={panel.stopping || panel.cleanBlock !== null} onClick={panel.stop}>
            {panel.stopping ? '正在停止' : '停止'}
          </button>
        </div>
        {panel.stopping && <p className="res-note">已请求停止，这一项完成后不再清理下一项</p>}
      </Shell>
    );
  }

  if (view.actionsOn && view.confirm?.kind === 'pick' && picked.length > 0) {
    return (
      <Shell error={error}>
        <div className="res-bar__row" role="group" aria-label="确认清理选中的项">
          <span className="res-bar__t">
            <Text>{`已选 ${picked.length} 项 · ${pickText(picked)}`}</Text>
          </span>
          <span className="res-btns">
            <YesButton label={`确认清理 ${picked.length} 项`} disabled={view.blocked || view.locked} onClick={view.runConfirm} />
            <button type="button" className="res-btn" onClick={view.cancelConfirm}>
              取消
            </button>
          </span>
        </div>
      </Shell>
    );
  }

  if (view.actionsOn && picked.length > 0) {
    const off = view.locked || view.blocked;
    return (
      <Shell error={error}>
        <div className="res-bar__row">
          <span className="res-bar__t">{`已选 ${picked.length} 项`}</span>
          <span className="res-btns">
            <button type="button" className="res-btn" onClick={() => view.setPicked(picked.map((i) => i.id), false)}>
              取消选择
            </button>
            <button
              type="button"
              className="res-btn res-btn--main"
              disabled={off}
              ref={view.trigger('pick')}
              onClick={() => view.openConfirm({ kind: 'pick' })}
            >
              {`清理选中的 ${picked.length} 项`}
            </button>
          </span>
        </div>
      </Shell>
    );
  }

  if (clean && clean.results.length > 0) {
    const ok = clean.results.filter((r) => r.ok).length;
    const stopped = clean.stopped || clean.results.some(isStopped);
    const untouched = clean.results.filter(isStopped).length;
    const bad = clean.results.length - ok - untouched;
    const total = clean.ids.length || clean.results.length;
    return (
      <Shell error={error}>
        <p className="res-bar__row" role="status">
          <span className="res-bar__t">
            {`已选 ${total} 项 · `}
            {stopped ? (
              <span className="res-t-end">{`已停止：清理了 ${ok} 项，其余未动`}</span>
            ) : (
              <span className="res-t-ok">{`已清理 ${ok} 项`}</span>
            )}
            {bad > 0 && ' · '}
            {bad > 0 && <span className="res-t-bad">{`${bad} 项未清理${stopped ? '' : '，原因写在那一行下面'}`}</span>}
          </span>
        </p>
      </Shell>
    );
  }

  if (error) return <Shell error={error}>{null}</Shell>;
  return null;
}
