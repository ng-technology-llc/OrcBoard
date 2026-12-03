/**
 * 宽屏首屏用不到的工作台部件一律从这一个入口按需下载（#2558）。
 * 分开写 import() 会让它们共用的模块被 vite.config.ts 第三组归进 shared-more，
 * 几乎每个画面首屏都要多下（诊断 #2535 实测 issues 超线）。本文件只做转出，不写逻辑。
 */
export { StatusSidebar } from './side/status/StatusSidebar';
export { default as WorkersBlock } from './side/workers/WorkersBlock';
export { WorkersSegment } from './panel/WorkersSegment';
export { LeadSettings } from './header/LeadSettings';
