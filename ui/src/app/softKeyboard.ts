/**
 * 软键盘：外壳里只挂一个实例（useSoftKeyboard），状态经 context 给工作台手机页等各处读。
 * 实例一多，每个都各自记「弹起前主区的位置」并在收起时放回，后一个读到的是已被排版挤回顶的 0，会把正确位置盖掉
 * （#1171，B-workbench-535）。所以别处只用 ui/softKeyboardContext 的 useSoftKeyboardState() 读，不要再调 useSoftKeyboard()。
 */
import { useState, useEffect, useLayoutEffect, useRef } from 'react';
import type { SoftKeyboardState } from '../ui/softKeyboardContext';

declare global {
  interface Window {
    /** 软键盘附件栏的高度（e2e 设的，真机上没有）；不设按 0 算（visualViewport 已把附件栏算在键盘里，#1616） */
    __kbAccessory?: number;
  }
}

/** 可视高度比这个宽度下见过的最高窗口矮这么多，就算键盘占掉了一截（见 docs/design/lead-desk.md「屏幕键盘」） */
export const KEYBOARD_SHORT_BY = 100;

/**
 * 键盘弹起的判定：当前可视高度比这个宽度下见过的最高窗口矮 KEYBOARD_SHORT_BY 以上。
 * iOS 只缩可视区域、Android 可能连窗口一起缩，所以和见过的最高的比，不和当前窗口的比：
 * 整页被缩到 430 高（真机只剩一屏、或窗口本来就矮）时同样算键盘弹起，排法一样处理。
 */
export function keyboardTakesHeight(tallest: number, current: number): boolean {
  return current < tallest - KEYBOARD_SHORT_BY;
}

export function isTouchDevice(): boolean {
  return (
    typeof window !== 'undefined' &&
    ('ontouchstart' in window || navigator.maxTouchPoints > 0)
  );
}

export function useSoftKeyboard(): SoftKeyboardState {
  const [isKeyboardUp, setIsKeyboardUp] = useState(false);
  const [isTouch, setIsTouch] = useState(() => isTouchDevice());
  // 收起时先在事件里放一次；这时底栏等还没重新渲染出来，主区比最终的矮，放回去的位置会被夹小。
  // 记下来，等 React 把收起后的版面提交完再放一次（#1171，B-workbench-535）。
  const restoreMainTo = useRef<number | null>(null);

  useLayoutEffect(() => {
    if (isKeyboardUp || restoreMainTo.current === null) return;
    const main = document.getElementById('main-content');
    if (main) main.scrollTop = restoreMainTo.current;
    restoreMainTo.current = null;
  }, [isKeyboardUp]);

  useEffect(() => {
    setIsTouch(isTouchDevice());

    const vv = window.visualViewport;
    if (!vv) return;

    // 键盘弹起时整页改成贴屏固定，内容变短、浏览器会把滚动位置归零；
    // 弹起前记下，收起后放回去，用户回到原来看的地方。
    // 窄屏外壳固定一屏，真正在滚的是主区（#main-content），整页的 scrollY 恒为 0，两处都记。
    let scrollBeforeKeyboard: number | null = null;
    let mainScrollBeforeKeyboard: number | null = null;
    const mainEl = () => document.getElementById('main-content');
    // 这个宽度下见过的最高视口：窗口本身变矮（窗口被缩、浏览器分屏）也要认作键盘弹起
    let tallest = 0;
    let tallestFor = 0;

    // 键盘占着时，把「屏幕上看到的那一块」写成变量：顶（offsetTop）和高（height）。
    // 真机 Safari 弹键盘是两步：先 resize（这一刻 offsetTop 还是 0），随后为了露出输入框把可视区域在页面里往下平移，
    // offsetTop 变大、只派发 scroll、不再派发 resize（#1352）。只在 resize 里读 offsetTop，平移以后贴着的就还是旧位置，
    // 输入框被推到屏幕上面、和键盘之间空一大片。所以 scroll 也要重读。
    const writeVisibleBox = () => {
      const root = document.documentElement.style;
      root.setProperty('--vv-top', `${Math.round(vv.offsetTop)}px`);
      root.setProperty('--vv-h', `${Math.floor(vv.height)}px`);
      // 软键盘占用的高度，供工作台各块读取
      const kbHeight = Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop));
      root.setProperty('--wb-kbd', `${kbHeight}px`);
    };

    const onVvScroll = () => {
      if (!document.documentElement.classList.contains('kb-bench')) return;
      writeVisibleBox();
    };

    const onVvResize = () => {
      const acc = window.__kbAccessory ?? 0;
      const width = Math.round(window.innerWidth);
      if (tallestFor !== width) {
        tallestFor = width;
        tallest = 0;
      }
      tallest = Math.max(tallest, Math.floor(vv.height));
      const isShort = vv.height < window.innerHeight - KEYBOARD_SHORT_BY || keyboardTakesHeight(tallest, Math.floor(vv.height));
      setIsKeyboardUp(isShort);

      if (isShort) {
        if (scrollBeforeKeyboard === null) scrollBeforeKeyboard = window.scrollY;
        if (mainScrollBeforeKeyboard === null) mainScrollBeforeKeyboard = mainEl()?.scrollTop ?? null;
        document.documentElement.classList.add('kb-bench');
        document.documentElement.style.setProperty('--kb-acc', `${acc}px`);
        writeVisibleBox();
      } else {
        document.documentElement.classList.remove('kb-bench');
        // 答题卡输入框那一套排法（工作台的 kb-card、收起底部导航的 kb-up）也跟着键盘收回：
        // 焦点还留在框里（接了实体键盘、浮动小键盘）时也不能让导航一直藏着（#1352）
        document.documentElement.classList.remove('kb-up', 'kb-card');
        document.documentElement.style.removeProperty('--vv-top');
        document.documentElement.style.removeProperty('--vv-h');
        document.documentElement.style.removeProperty('--kb-acc');
        document.documentElement.style.removeProperty('--wb-kbd');
        if (scrollBeforeKeyboard !== null) {
          window.scrollTo(0, scrollBeforeKeyboard);
          scrollBeforeKeyboard = null;
        }
        if (mainScrollBeforeKeyboard !== null) {
          const main = mainEl();
          if (main) main.scrollTop = mainScrollBeforeKeyboard;
          restoreMainTo.current = mainScrollBeforeKeyboard;
          mainScrollBeforeKeyboard = null;
        }
      }
    };

    vv.addEventListener('resize', onVvResize);
    vv.addEventListener('scroll', onVvScroll);
    onVvResize();

    return () => {
      vv.removeEventListener('resize', onVvResize);
      vv.removeEventListener('scroll', onVvScroll);
      document.documentElement.classList.remove('kb-bench');
      document.documentElement.style.removeProperty('--wb-kbd');
    };
  }, []);

  return { isKeyboardUp, isTouch };
}
