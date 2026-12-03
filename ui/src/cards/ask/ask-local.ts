/**
 * 答题卡在本机记住的小东西：出处展开没有、没发出去的草稿
 *
 * 只是每个浏览器的便利（刷新或重新列题后找回），不是要和后台对账的状态；
 * 存取都包在 try/catch 里，存不了（隐私窗口、禁用存储）时卡片照常显示。
 * 不变式：没有类型断言（as const 除外）。
 */

const PREFIX = 'orcboard.ask.';

/** 同一张卡的稳定编号：领队重新列题、编号变了也认得出是同一道题 */
export function localCardKey(pane: string, title: string): string {
  return `${pane}|${title.trim()}`;
}

export function readLocal(kind: 'source' | 'draft', cardKey: string): string | null {
  try {
    return window.localStorage.getItem(`${PREFIX}${kind}.${cardKey}`);
  } catch {
    return null;
  }
}

export function writeLocal(kind: 'source' | 'draft', cardKey: string, value: string | null): void {
  try {
    const name = `${PREFIX}${kind}.${cardKey}`;
    if (value === null || value === '') window.localStorage.removeItem(name);
    else window.localStorage.setItem(name, value);
  } catch {
    // 存不下就算了：卡片本身照常工作
  }
}
