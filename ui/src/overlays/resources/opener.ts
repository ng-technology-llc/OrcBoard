/**
 * 打开存储清理的入口记忆：Safari 点按钮不给它焦点，所以自己记下点的是哪个入口，关掉后把焦点还给它。
 * 模块一加载就开始记（弹层登记表启动时就载入各弹层的 index.ts）。
 */

const ENTRY = '[data-action="resources"], [data-entry="resources"], [data-open-resources]';

let opener: HTMLElement | null = null;

if (typeof window !== 'undefined') {
  window.addEventListener(
    'click',
    (event) => {
      const t = event.target;
      const hit = t instanceof Element ? t.closest(ENTRY) : null;
      if (hit instanceof HTMLElement) opener = hit;
    },
    true,
  );
}

export function rememberedOpener(): HTMLElement | null {
  return opener;
}
