/**
 * 详情侧栏的弹层入口：读地址里的 `detail` 参数（task:<编号> 或 worker:<窗格>），
 * 用看板数据渲染 DetailSheet。关闭时把 `detail` 参数从地址里拿掉，页面路由不动。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useState, type ReactElement } from 'react';
import { useBoard } from '../../api/board';
import { DetailSheet } from './DetailSheet';
import { parseDetailParam, readDetailParam, readFromFull, type DetailTarget } from './target';

/** 关闭时从地址里去掉 detail 参数，保留其余的路由和查询。 */
function clearDetailParam(): void {
  try {
    const url = new URL(window.location.href);
    const hashHasQuery = url.hash.includes('?');
    if (hashHasQuery) {
      const cut = url.hash.indexOf('?');
      const path = url.hash.slice(0, cut);
      const params = new URLSearchParams(url.hash.slice(cut + 1));
      params.delete('detail');
      const rest = params.toString();
      url.hash = rest ? `${path}?${rest}` : path;
    } else {
      url.searchParams.delete('detail');
    }
    window.history.replaceState(window.history.state, '', url.toString());
    // replaceState 不会触发 hashchange，路由就不知道地址变了，外壳会以为侧栏还开着，关掉后焦点还不回去（#1539）。
    // 这里补发一次：路由照常读地址、更新画面（序号留在 history.state 里，不会被当成新的一条）。
    window.dispatchEvent(new HashChangeEvent('hashchange'));
  } catch {
    // 地址不可写（例如某些嵌入环境）时，只是关不掉地址里的参数，侧栏照样关闭
  }
}

export function DetailOverlay(): ReactElement {
  const board = useBoard();
  const [target, setTarget] = useState<DetailTarget | null>(() =>
    parseDetailParam(readDetailParam(window.location)),
  );
  const [open, setOpen] = useState<boolean>(target !== null);
  // 从「完整简报」里点开的（3.7）：左上角给「‹ 返回」，关掉时还原完整简报并把焦点还给那个工人
  const [fromFull, setFromFull] = useState<boolean>(() => readFromFull(window.location));

  const onBack = useCallback(() => {
    setOpen(false);
  }, []);

  const onOpenChange = useCallback((next: boolean) => {
    setOpen(next);
  }, []);

  // 关闭后再把 detail 参数拿掉、卸掉侧栏：侧栏要先以「已关闭」渲染一次，
  // 面板（ui/Sheet）才会在自己的 effect 里把焦点还给打开它的那一行（子的 effect 先于这里的执行）。
  // 关闭和卸载放在同一次渲染里，焦点就回不去了。
  useEffect(() => {
    if (open || target === null) return;
    clearDetailParam();
    setTarget(null);
    // 回到完整简报：把 full-open 交还给现状栏，它自己会把焦点放回刚才点的那个工人（lt-side-full 的 key 记着）
    if (fromFull) window.dispatchEvent(new CustomEvent('ab-detail-back'));
    setFromFull(false);
  }, [open, target]);

  if (!target) return <></>;

  return (
    <DetailSheet
      target={target}
      board={board.data}
      offline={board.disconnected}
      open={open}
      onOpenChange={onOpenChange}
      onBack={fromFull ? onBack : undefined}
    />
  );
}

export default DetailOverlay;
