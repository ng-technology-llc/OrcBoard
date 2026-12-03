/**
 * 存储清理对话框（地址 `#resources`）。
 *
 * 依据：docs/design/resources-panel.md。
 * 外框是 ui/Sheet 的面板（#1662）：≥1024 居中浮卡（一栏，宽 820），窄于 1024 底部升起的全高面板；
 * 头部「存储清理」加圆形关闭键（和模型设置同一个样子），中间滚动，底部操作条贴底。
 * Esc 一次退一层：先收起展开的确认，再关对话框；焦点回到打开它的地方。
 * 清理完不自动重查。
 *
 * 不变式：没有类型断言（as const 除外）；不引用别的画面、不直接引用 Radix（外框经 ui/Sheet）；数数只经 model/counts.ts 的画面外壳。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useBoard } from '../../api/board';
import { Sheet } from '../../ui/Sheet';
import { useRegisterLayer } from '../../ui/Layers';
import { AutoCleanBlock } from './AutoCleanBlock';
import { BottomBar } from './BottomBar';
import { isRemoteBoard, useBannerLine } from './hooks';
import { isStopped, selectable, splitItems, whatShown, type CleanResult } from './resourcesModel';
import { rememberedOpener } from './opener';
import { AutoSection, ChooseSection, KeepSection, NothingToClean, StalledSection, UncheckedBlock } from './Sections';
import { StatusRow } from './StatusRow';
import { useResourcesPanel } from './useResourcesPanel';
import { confirmKey, ViewContext, type Confirm, type View } from './viewContext';
import './resources.css';

/** 与 app/OverlayHost.tsx 的 OVERLAY_CLOSE_EVENT 同名（弹层不引用 app/） */
const CLOSE_EVENT = 'ab-overlay-close';
const OVERLAY_ID = 'resources';

export function ResourcesDialog(): React.JSX.Element {
  const { data: board, isDisconnected } = useBoard();
  const remote = isRemoteBoard(board);
  const panel = useResourcesPanel({ offline: isDisconnected, remote });
  const bannerLine = useBannerLine(isDisconnected);

  const [open, setOpen] = useState(true);
  const [selected, setSelected] = useState<ReadonlySet<string>>(new Set());
  const [confirm, setConfirm] = useState<Confirm | null>(null);
  const [focusKey, setFocusKey] = useState<string | null>(null);
  const [groups, setGroups] = useState<Record<string, boolean>>({});
  const triggers = useRef(new Map<string, HTMLElement>());
  const confirmRef = useRef<Confirm | null>(null);
  confirmRef.current = confirm;

  const { data, stale } = panel;
  const parts = useMemo(() => splitItems(data?.items ?? []), [data]);
  const shown = whatShown(data, stale, panel.loadError);
  const running = data?.state === 'running' || panel.checking;
  const locked = running || data?.state === 'cleaning' || data?.state === 'waiting' || panel.cleaningBusy;
  const blocked = remote || isDisconnected;
  const actionsOn = shown.actions && !stale;

  const options = useMemo(() => selectable(parts), [parts]);
  const picked = useMemo(() => options.filter((i) => selected.has(i.id)), [options, selected]);

  // 列表变了、出错或失效：勾选只留仍在列表上的项
  useEffect(() => {
    setSelected((old) => {
      const keep = actionsOn ? options.filter((i) => old.has(i.id)).map((i) => i.id) : [];
      return keep.length === old.size ? old : new Set(keep);
    });
  }, [options, actionsOn]);

  const results = useMemo(() => {
    const map = new Map<string, CleanResult>();
    for (const r of data?.clean?.results ?? []) if (!isStopped(r)) map.set(r.id, r);
    return map;
  }, [data]);
  const currentId = data?.state === 'cleaning' ? (data.clean?.current ?? '') : '';

  const cancelConfirm = useCallback(() => {
    const c = confirmRef.current;
    if (!c) return;
    setConfirm(null);
    setFocusKey(confirmKey(c));
  }, []);

  useEffect(() => {
    if (focusKey && confirm === null) {
      triggers.current.get(focusKey)?.focus();
      setFocusKey(null);
    }
  }, [focusKey, confirm]);

  // 确认展开时，Esc 先收起它；它在对话框这一层之上
  useRegisterLayer({ id: 'resources-confirm', isOpen: confirm !== null, close: cancelConfirm });

  const setPicked = useCallback((ids: readonly string[], on: boolean) => {
    setSelected((old) => {
      const next = new Set(old);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
    if (confirmRef.current?.kind === 'pick') setConfirm(null);
  }, []);

  const runConfirm = useCallback(() => {
    const c = confirmRef.current;
    if (!c || locked || blocked || !actionsOn) {
      setConfirm(null);
      return;
    }
    const ids = c.kind === 'pick' ? picked.map((i) => i.id) : [c.id];
    setConfirm(null);
    setSelected((old) => new Set([...old].filter((id) => !ids.includes(id))));
    panel.clean(ids);
  }, [locked, blocked, actionsOn, picked, panel]);

  const trigger = useCallback(
    (key: string) => (el: HTMLElement | null) => {
      if (el) triggers.current.set(key, el);
      else triggers.current.delete(key);
    },
    [],
  );

  const view: View = {
    panel,
    parts,
    locked,
    blocked,
    actionsOn,
    selected,
    setPicked,
    confirm,
    openConfirm: setConfirm,
    cancelConfirm,
    runConfirm,
    results,
    currentId,
    trigger,
    isOpenGroup: (key) => groups[key] === true,
    toggleGroup: (key) => setGroups((old) => ({ ...old, [key]: old[key] !== true })),
    picked,
  };

  // 打开时的入口：卸载（宿主回到原画面）后把焦点还给它，推迟一拍等对话框部件自己的归还结束
  const [opener] = useState<HTMLElement | null>(() => rememberedOpener());
  const dismissedRef = useRef(false);
  useEffect(
    () => () => {
      if (!dismissedRef.current || !opener) return;
      setTimeout(() => {
        if (opener.isConnected) opener.focus();
      }, 0);
    },
    [opener],
  );

  // 关掉：对话框先关，再请宿主回到打开之前的地址
  useEffect(() => {
    if (open) return;
    dismissedRef.current = true;
    window.dispatchEvent(new CustomEvent(CLOSE_EVENT, { detail: OVERLAY_ID }));
  }, [open]);

  return (
    <ViewContext.Provider value={view}>
      <Sheet
        open={open}
        onOpenChange={(next) => {
          if (!next) setOpen(false);
        }}
        title="存储清理"
        className="res-dialog"
      >
        <div className="res-body">
          <StatusRow bannerLine={bannerLine} remote={remote} />
          <UncheckedBlock list={data?.unchecked ?? []} />
          {shown.list && (
            <>
              <AutoCleanBlock />
              <NothingToClean />
              <AutoSection />
              <ChooseSection />
              <StalledSection />
              <KeepSection />
            </>
          )}
        </div>
        <BottomBar />
      </Sheet>
    </ViewContext.Provider>
  );
}

export default ResourcesDialog;
