/**
 * 项目页打开详情侧栏的入口：把地址写成 `…?detail=task:<编号>` 或 `…?detail=worker:<窗格>`（#900 的约定）。
 * 侧栏自己读地址；项目页只管写。原有的路径和其它查询参数保留，已有的 detail 换掉。
 * 纯函数加一个写地址的小函数；不变式：没有类型断言（as const 除外）。
 */

/** 在地址里写上 detail=<值>；不对值编码，保持 worker:w1:x1 的写法。 */
export function withDetail(hash: string, value: string): string {
  const raw = hash.replace(/^#/, '');
  const cut = raw.indexOf('?');
  const path = cut === -1 ? raw : raw.slice(0, cut);
  const query = cut === -1 ? '' : raw.slice(cut + 1);
  const kept = query.split('&').filter((kv) => kv !== '' && !kv.startsWith('detail='));
  return `#${path}?${[...kept, `detail=${value}`].join('&')}`;
}

export function detailTask(id: string): string {
  return `task:${id}`;
}

export function detailWorker(pane: string): string {
  return `worker:${pane}`;
}

/** 把当前地址改成打开详情；地址不可写时什么也不做。 */
export function openDetail(value: string): void {
  window.location.hash = withDetail(window.location.hash, value);
}
