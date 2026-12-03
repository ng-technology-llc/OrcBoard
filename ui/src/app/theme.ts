/**
 * 主题：一律浅色（#1628）
 *
 * 规范：新外观这次只做浅色，深色暂停（#1621 方案 1.7）。
 * - 不看系统深浅色、不看本机记的偏好 ab-theme（api/prefs.ts 里照旧记着，只是不读）、不认 `?theme=`
 * - html 上的 data-theme 一律写 light；tokens.css 里 :root[data-theme="dark"] 的取值留着，以后加深色从那里起
 * - 页头的 theme-color 固定为新页面底色 --canvas（#F6F6F4）
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

export type AppTheme = 'light';

/** 新页面底色，和 tokens.css 的 --canvas 同值 */
export const PAGE_CANVAS = '#F6F6F4';

function updateThemeColorMeta(): void {
  if (typeof document === 'undefined') return;
  // 页头里按系统深浅色写好了两条带 media 的声明；这里放一条不带 media 的在最前面，
  // 浏览器取第一条匹配的，系统深色下也是新页面底色。
  let meta = document.querySelector<HTMLMetaElement>('meta[name="theme-color"]:not([media])');
  if (!meta) {
    meta = document.createElement('meta');
    meta.setAttribute('name', 'theme-color');
    document.head.insertBefore(meta, document.head.firstChild);
  }
  meta.setAttribute('content', PAGE_CANVAS);
}

export function initTheme(): AppTheme {
  if (typeof document !== 'undefined') {
    document.documentElement.setAttribute('data-theme', 'light');
    updateThemeColorMeta();
  }
  return 'light';
}
