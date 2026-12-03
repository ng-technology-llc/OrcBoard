/**
 * 版式探针的量结果类型。单独一个文件，是因为探针函数（layout-probe.ts）和断言（layout.ts）
 * 都要用它，放任一边都会让那边超过 400 行。
 */
export interface LayoutProbeResult {
  w: number;
  h: number;
  hscroll: boolean;
  spill: string[];
  spillN: number;
  textOverlap: string[];
  textOverlapN: number;
  minFs: number;
  minFsEl: string;
  maxChars: number;
  maxCharsEl: string;
  smallTaps: string[];
  smallTapsN: number;
  taps: number;
  tapOverlaps: string[];
  tapOverlapN: number;
  minContrast: number;
  minContrastEl: string;
  /** 对比度检查实际量到的元素数（0 表示检查没有量到任何东西） */
  contrastN: number;
  /** 页面里可见的状态词（.sw）个数 */
  swN: number;
  mkBad: string[];
  mkBadN: number;
}
