/**
 * 存储清理弹层登记（#resources，open: 'route'）
 *
 * 由 app/OverlayHost 按 #resources 挂载，叠在原画面上；左栏、「更多」、工作台的「去存储清理」都是把地址改成 #resources。
 * 关闭（Esc、关闭、点遮罩）时对话框发出 ab-overlay-close 事件（detail 为 resources），由宿主回到打开它的原画面。
 * 不变式：没有类型断言（as const 除外）。
 */

import { defineOverlay } from '../../define/define';
import { ResourcesDialog } from './ResourcesDialog';
import './opener';

export default defineOverlay({
  id: 'resources',
  open: 'route',
  component: ResourcesDialog,
});
