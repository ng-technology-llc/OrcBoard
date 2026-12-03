/**
 * 润色：整理稿的核对和状态句。纯函数，不碰 DOM。
 * 不变式：没有类型断言（as const 除外）。
 */

export type TidyPhase = 'idle' | 'pending' | 'done' | 'undone' | 'kept' | 'error';

export interface TidyState {
  phase: TidyPhase;
  /** 整理前的原话（输入框里整段，含图片标记） */
  original: string;
  /** 整理稿（phase 为 done 时） */
  text: string;
  /** 现在发送键该直接发出的那段话；输入框里的字和它不同就要重新整理 */
  settled: string | null;
  /** 整理超过 3 秒 */
  slow: boolean;
  error: string;
}

export const IDLE: TidyState = { phase: 'idle', original: '', text: '', settled: null, slow: false, error: '' };

/** 整理超过这个时间提示「还在整理」 */
export const TIDY_SLOW_MS = 3000;
/** 整理超过这个时间当作失败 */
export const TIDY_TIMEOUT_MS = 20_000;
export const TIMEOUT_REASON = '20 秒没有回应';

/** 原话里的文件路径、常量名、驼峰名、#单号、网址：整理稿里不许丢 */
const KEYWORDS: RegExp[] = [
  /(?:https?:\/\/)?[A-Za-z0-9_.-]+(?:\/[A-Za-z0-9_.@-]+)+(?:\.[A-Za-z0-9]+)?/g,
  /\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b/g,
  /\b[a-z]+(?:[A-Z][a-z0-9]+){2,}\b/g,
  /\b[\w-]+\.(?:ts|tsx|js|mjs|json|py|md|css|html|sh|yml|yaml|toml|png|jpg)\b/g,
  /#\d+/g,
];

export function missingKeywords(original: string, tidied: string): string[] {
  const lost = new Set<string>();
  for (const re of KEYWORDS) {
    for (const hit of original.match(re) ?? []) {
      if (!tidied.includes(hit)) lost.add(hit);
    }
  }
  return [...lost];
}

/** 触屏（没有 Esc 的设备）不提 Esc */
export function isTouchOnly(): boolean {
  return typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('(hover: none) and (pointer: coarse)').matches;
}

export function errorLine(reason: string): string {
  if (reason === TIMEOUT_REASON) return `▲ 整理失败：${reason}。再按发送会发出原话`;
  return `▲ 整理失败：${reason}。原话还在框里，再按发送会发出原话`;
}

/** 整理中、整理完、失败时输入框下方的那一句；没有话要说返回空串 */
export function tidyStatusLine(state: TidyState, touch: boolean): string {
  switch (state.phase) {
    case 'pending':
      return `${state.slow ? '还在整理，模型回得慢' : '正在整理'}（${touch ? '点「取消整理」停下' : '点「取消整理」或按 Esc 停下'}）`;
    case 'done':
      return touch ? '已整理，再按发送即发出' : '已整理，再按发送即发出 · Esc 回到原话';
    case 'undone':
      return '已回到原话，再按发送即发出原话';
    case 'kept':
      return '整理稿未通过核对，框里仍是原话；再按发送即发出原话';
    case 'error':
      return errorLine(state.error);
    default:
      return '';
  }
}
