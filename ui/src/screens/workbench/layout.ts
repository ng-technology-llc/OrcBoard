/**
 * 工作台排法：宽度决定栏数，目录决定一块放在哪一栏。纯函数，不碰 DOM。
 * 不变式：除 as const 外没有类型断言。
 */

/** 一块挂在哪个位置；status、side-a、side-b 只在窄于 1024 的块式工作台里排（宽屏收进「工人和需求」面板，#1643） */
export type SlotId = 'header' | 'status' | 'conversation' | 'side-a' | 'side-b';

/** 窄屏底部切换的三个视图；「对话」固定是 conversation，另两个各对应一个次栏位置 */
export type NarrowView = 'conversation' | 'asks' | 'workers';

export const NARROW_VIEWS: readonly NarrowView[] = ['conversation', 'asks', 'workers'];

export const NARROW_VIEW_LABELS: Record<NarrowView, string> = {
  conversation: '聊天',
  asks: '需求',
  workers: '工人',
};

/**
 * 窄屏每个视图显示哪些位置。对话视图上方带现状摘要（现状块自己在窄屏收成摘要，
 * 点开才是「完整简报」）；「你交代的事」是 side-a，「工人」是 side-b。
 */
export const NARROW_VIEW_SLOTS: Record<NarrowView, readonly SlotId[]> = {
  conversation: ['status', 'conversation'],
  asks: ['side-a'],
  workers: ['side-b'],
};

/**
 * 块目录（相对 screens/workbench/）到位置的映射。
 * 同一位置内按本表出现的先后排：对话在上，输入在最下。
 * 新增一块加一行（同一位置内的先后就是画面上的上下）；表里没有的目录不挂。
 * 终端块（对话框题卡、实时屏幕）在对话里。≥2880 的停靠栏去掉了（#1643），「领队在做什么」在面板「领队」段。
 */
export const BLOCK_SLOTS: readonly { dir: string; slot: SlotId }[] = [
  { dir: 'header', slot: 'header' },
  { dir: 'conversation/timeline', slot: 'conversation' },
  { dir: 'terminal', slot: 'conversation' },
  { dir: 'cards', slot: 'conversation' },
  { dir: 'conversation/held', slot: 'conversation' },
  { dir: 'conversation/quote', slot: 'conversation' },
  { dir: 'conversation/compose', slot: 'conversation' },
  { dir: 'side/status', slot: 'status' },
  { dir: 'side/requests', slot: 'side-a' },
  // 工人块宽屏并进进度块（side/status 的 ProgressSection），这一条只在窄屏「工人」页签里挂
  { dir: 'side/workers', slot: 'side-b' },
];

export type LayoutKind = 'narrow' | 'single' | 'two';

/** 「工人和需求」面板怎么摆：窄于 1024 不在块式工作台里挂；1024–1279 盖在对话上；≥1280 和对话并排 */
export type PanelMode = 'none' | 'float' | 'side';

export interface WorkbenchLayout {
  kind: LayoutKind;
  /** 窄于 1024：只有一栏，次栏的内容靠底部切换；1024 起没有切换条（#1643） */
  switcher: boolean;
  /** 页头横跨所有栏，和各栏用同一个居中宽度 */
  headerSpansColumns: boolean;
  /** 从左到右的栏，每栏按序放哪些位置 */
  columns: readonly (readonly SlotId[])[];
  /** 「工人和需求」面板的摆法 */
  panel: PanelMode;
}

/**
 * 窄于 1024：一栏（现状摘要加对话），底部切换「聊天 / 需求 / 工人」。
 * 1024 起只排一栏对话（最宽 720 居中），进度、需求、工人、领队在做什么都在「工人和需求」面板里（#1643，方案 #1621 2.2）：
 * 1024–1279 面板盖在对话上（kind single），≥1280 和对话并排（kind two：对话加面板两栏）；≥1920、≥2880 不再加栏。
 */
export function computeWorkbenchLayout(width: number): WorkbenchLayout {
  if (width < 1024) {
    return { kind: 'narrow', switcher: true, headerSpansColumns: true, columns: [['status', 'conversation']], panel: 'none' };
  }
  if (width < 1280) {
    return { kind: 'single', switcher: false, headerSpansColumns: true, columns: [['conversation']], panel: 'float' };
  }
  return { kind: 'two', switcher: false, headerSpansColumns: true, columns: [['conversation']], panel: 'side' };
}

/** 面板开关记在本机的键（按设备记，不分项目） */
export const PANEL_OPEN_KEY = 'orcboard.workbench.lead-panel';

/** 本机没有记录时面板开不开：≥1280 开着（和对话并排），1024–1279 关着（那里面板盖在对话上） */
export function defaultPanelOpen(width: number): boolean {
  return width >= 1280;
}

/** 读本机记下的开关：'open'、'closed' 之外（含没有记录、读不了）都是 null */
export function parsePanelOpen(raw: string | null | undefined): boolean | null {
  if (raw === 'open') return true;
  if (raw === 'closed') return false;
  return null;
}

/** 窄屏底部切换：从地址尾巴或存下的视图名取；认不出的回到对话 */
export function parseNarrowView(raw: string | null | undefined): NarrowView {
  for (const v of NARROW_VIEWS) {
    if (v === raw) return v;
  }
  return 'conversation';
}

/** 从 `./side/status/index.tsx` 这样的 glob 路径取出块目录 `side/status`；不是块路径返回 null */
export function blockDirOf(globPath: string): string | null {
  const m = /^\.\/(.+)\/index\.tsx$/.exec(globPath);
  return m && m[1] ? m[1] : null;
}

/** 目录对应的位置；表里没有的返回 null */
export function slotOfDir(dir: string): SlotId | null {
  for (const e of BLOCK_SLOTS) {
    if (e.dir === dir) return e.slot;
  }
  return null;
}

/** 位置内的块目录，按 BLOCK_SLOTS 的先后 */
export function dirsInSlot(slot: SlotId): string[] {
  return BLOCK_SLOTS.filter((e) => e.slot === slot).map((e) => e.dir);
}

/**
 * 从地址里取工作区：`#leads/<ws>`、`#lead/<ws>`、`#workbench?ws=<ws>`；旧书签 `#workbench?project=<ws>` 也认（#1528）。
 * 取不到返回空串。
 */
export function wsFromHash(hash: string): string {
  const raw = hash.replace(/^#\/?/, '');
  const [path = '', query = ''] = raw.split('?');
  const params = new URLSearchParams(query);
  const fromQuery = params.get('ws');
  if (fromQuery) return fromQuery;
  const fromProject = params.get('project');
  if (fromProject) return fromProject;
  const parts = path.split('/').filter(Boolean);
  const head = parts[0];
  if ((head === 'leads' || head === 'lead' || head === 'workbench') && parts[1]) return parts[1]; // copy-ok: 路由路径匹配
  return '';
}
