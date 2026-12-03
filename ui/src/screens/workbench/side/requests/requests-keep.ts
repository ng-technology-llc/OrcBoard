/**
 * 「你交代的事」块的展开状态，跨挂载保留（#1273）。
 *
 * 窄于 1280 时整块不在画面上，挂回来时组件自己的状态会跟着没：
 * 「跟进」的框和草稿、进行中的「其余 N 项」、折起的各段都会被复位，
 * 写了一半的字就看不见了。所以这些放在模块里，卸掉再挂上还在。
 * 只在本页面会话里有效，刷新即清空；按项目和项分开存。
 */

// ---- 「跟进」：按项目和项存 ----

export interface FollowUpState {
  /** 输入框是否展开 */
  open: boolean;
  /** 草稿：输入框收起或卸掉以后，再打开时还原 */
  draft: string;
  /** 光标起点（框卸掉前记下，挂回来时还原）；框没有展开过或已收起时为 null */
  selStart: number | null;
  /** 光标终点，同上 */
  selEnd: number | null;
  /** 框卸掉前有没有焦点（有就挂回来时把焦点放回去） */
  focused: boolean;
}

const EMPTY_FOLLOW_UP: FollowUpState = { open: false, draft: '', selStart: null, selEnd: null, focused: false };
const followUps = new Map<string, FollowUpState>();

/** 读一项的展开状态和草稿；没有记录就是收起、空草稿 */
export function followUpOf(key: string): FollowUpState {
  return followUps.get(key) ?? EMPTY_FOLLOW_UP;
}

/** 改一项的部分字段，其余保持原样 */
export function setFollowUp(key: string, patch: Partial<FollowUpState>): void {
  followUps.set(key, { ...followUpOf(key), ...patch });
}

// ---- 块级：「进行中」的「其余 N 项」和各段的折叠，按工作区存 ----

export interface BlockViewState {
  /** 进行中是否全部展开 */
  doingAll: boolean;
  /** 各折起的段：段名 → 是否展开 */
  openFolds: Record<string, boolean>;
}

const EMPTY_BLOCK_VIEW: BlockViewState = { doingAll: false, openFolds: {} };
const blockViews = new Map<string, BlockViewState>();

/** 读一个工作区的块展开状态；没有记录就是默认（进行中折叠、各段收起） */
export function blockViewOf(ws: string): BlockViewState {
  return blockViews.get(ws) ?? EMPTY_BLOCK_VIEW;
}

/** 改一个工作区的块展开状态的部分字段，其余保持原样 */
export function setBlockView(ws: string, patch: Partial<BlockViewState>): void {
  blockViews.set(ws, { ...blockViewOf(ws), ...patch });
}

/** 清掉全部记录。同一个模块在一个测试文件里跨用例共用，测试之间要清一次 */
export function resetRequestsKeep(): void {
  followUps.clear();
  blockViews.clear();
}
