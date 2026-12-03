/**
 * 远程机器弹层登记（#machines，open: 'route'，#2613）
 *
 * 由 app/OverlayHost 按 #machines 挂载，叠在原画面上；左栏底部「远程机器」按钮把地址改成 #machines。
 * 关闭（Esc、关闭键、点外面）即回到打开它的原画面。
 */

import { defineOverlay } from '../../define/define';
import { MachinesDialog } from './MachinesDialog';

export default defineOverlay({
  id: 'machines',
  open: 'route',
  component: MachinesDialog,
});
