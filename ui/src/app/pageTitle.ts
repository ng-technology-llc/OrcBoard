/**
 * 顶栏与网页标题：写项目名，不写内部编号（#1192，D-6）
 *
 * 地址里的编号（w1）只用来找项目；标题里出现的编号换成看板里的项目名。
 * 不变式：除 as const 外禁止一切类型断言。
 */

export interface TitledRoute {
  routeId: string;
  title: string;
  params: Record<string, string>;
}

/** 看板里这个编号对应的项目名；没有名字时用编号；看板里没有或还没到时返回 undefined */
export function projectNameOf(
  projects: readonly { id: string; name?: string | null }[] | undefined,
  ws: string,
): string | undefined {
  const found = projects?.find((p) => p.id === ws);
  if (!found) return undefined;
  return found.name || found.id;
}

/**
 * 顶栏写的页名。项目页只写项目名（看板还没到时写「项目」，不写编号）；
 * 其它带项目的画面，把标题末尾的编号换成项目名；没有项目的画面原样返回标题。
 */
export function headerTitle(route: TitledRoute, projectName: string | undefined): string {
  const ws = route.params.ws;
  if (route.routeId === 'project') {
    return projectName ?? '项目';
  }
  if (!ws || projectName === undefined) return route.title;
  const suffix = `· ${ws}`;
  return route.title.endsWith(suffix)
    ? `${route.title.slice(0, route.title.length - suffix.length)}· ${projectName}`
    : route.title;
}
