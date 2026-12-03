/**
 * 把输入框带进视野（#1252 发送框、#1288 「跟进」和答题卡「自行填写」共用）。
 *
 * 矮屏键盘弹起时，浏览器自己的焦点滚动在 Linux WebKit 上只滚一半：框几何上在窗口里，
 * 却落在某层滚动容器的裁剪外面，中心点被外壳的底部导航盖住（#1288 复现：Chrome 390 盖住的是底部导航的「领队」按钮，
 * WebKit 390 是「待你决定」按钮和导航条本身）。所以「露全了没有」要把每层滚动容器的裁剪都算进去。
 */

import { useEffect } from 'react';

/**
 * 框是不是完整露在屏幕上：窗口和每一层会裁剪它的滚动容器（overflow 不是 visible）都要放得下。
 * 滚动容器的边允许差 1 像素：滚动位置取整，框高带小数，滚到刚好露全时底边会多出零点几像素（实测 372.19 对 372.00），
 * 为这点差再把整页滚一遍会把框上面的最后一条消息滚出屏幕；窗口的边不留余量
 */
export function isFullyInView(el: HTMLElement): boolean {
  const r = el.getBoundingClientRect();
  let top = 0;
  let bottom = window.innerHeight;
  for (let p = el.parentElement; p && p !== document.documentElement; p = p.parentElement) {
    const cs = getComputedStyle(p);
    if (cs.overflowY === 'visible') continue;
    const b = p.getBoundingClientRect();
    top = Math.max(top, b.top + (Number.parseFloat(cs.scrollPaddingTop) || 0) - 1);
    bottom = Math.min(bottom, b.bottom - (Number.parseFloat(cs.scrollPaddingBottom) || 0) + 1);
  }
  return r.top >= top && r.bottom <= bottom;
}

/**
 * 把框带进视野。先只滚到刚好露全（nearest）：这样只动真正裁掉了框的那一层，框上面的最后一条消息不被一起滚走；
 * 滚完仍有半像素在外面（框顶或底贴着页边，高度带小数）再滚到正中
 */
export function bringIntoView(el: HTMLElement): void {
  if (isFullyInView(el)) return;
  el.scrollIntoView({ block: 'nearest' });
  if (!isFullyInView(el)) el.scrollIntoView({ block: 'center' });
}

/**
 * 光标在框里时，屏幕键盘弹起、窗口变矮都把框带回视野；框本来就完整露着时不动。
 * 光标刚进框时浏览器自己会滚一次，但滚多少看引擎：Linux 的 WebKit 在对话栏只有 240 高时只滚了一半，
 * 框停在栏的裁剪框外、被底部导航压着。浏览器那一滚在下一帧才落地，所以等落地后（两帧）再核一次。
 *
 * `getField` 取框的元素；`deps` 变了（框换了、展开了）就重新挂监听。框还没挂上时什么也不做。
 */
export function useKeepInView(getField: () => HTMLElement | null, deps: readonly unknown[]): void {
  useEffect(() => {
    const field = getField();
    if (!field) return undefined;
    const bring = () => {
      if (!field.isConnected || document.activeElement !== field) return;
      bringIntoView(field);
    };
    const afterFocus = () => {
      window.requestAnimationFrame(() => window.requestAnimationFrame(bring));
    };
    field.addEventListener('focus', afterFocus);
    window.addEventListener('resize', bring);
    window.visualViewport?.addEventListener('resize', bring);
    return () => {
      field.removeEventListener('focus', afterFocus);
      window.removeEventListener('resize', bring);
      window.visualViewport?.removeEventListener('resize', bring);
    };
    // getField 由调用方保证稳定（取 ref），重挂只看 deps
  }, deps);
}
