/**
 * 领队的顺序：置顶的排最上面（#1503）
 *
 * 规则（docs/design/shell.md「左栏」）：
 * - 置顶的领队排在最前，按置顶的先后排（看板 board.rail_pins 就是这个顺序，先置顶的在前）；
 * - 其余照旧按名字（zh-CN）排；
 * - 置顶列表里有、但看板上已经没有的领队跳过（项目不在了，置顶记录留着也不占位）。
 *
 * 左栏（app/Rail）和手机领队列表（screens/leads/leadRows）共用这里，两边的顺序不会各排各的。
 * 不变式：没有类型断言（as const 除外）。
 */

export interface OrderableLead {
  id: string;
  name: string;
}

/**
 * 看板里置顶的领队 id，按置顶的先后。只读 board.rail_pins 这一个字段；没有它（旧版后台、手写夹具）当作没有置顶。
 * 参数只要求这一段结构，整份看板（Board）和只带这一段的对象都能传。
 */
export function railPinsOf(board: { board?: { rail_pins?: string[] } | null } | undefined): readonly string[] {
  const pins = board?.board?.rail_pins;
  if (!Array.isArray(pins)) return [];
  return pins.filter((id): id is string => typeof id === 'string' && id !== '');
}

/** 领队排好的顺序：置顶的（按置顶先后）在前，其余按名字。不改动传入的数组。 */
export function orderLeads<T extends OrderableLead>(leads: readonly T[], pins: readonly string[]): T[] {
  const rank = new Map<string, number>();
  pins.forEach((id, index) => {
    if (!rank.has(id)) rank.set(id, index);
  });

  const pinned: T[] = [];
  const rest: T[] = [];
  for (const lead of leads) {
    if (rank.has(lead.id)) pinned.push(lead);
    else rest.push(lead);
  }
  pinned.sort((a, b) => (rank.get(a.id) ?? 0) - (rank.get(b.id) ?? 0));
  rest.sort((a, b) => a.name.localeCompare(b.name, 'zh-CN'));
  return [...pinned, ...rest];
}
