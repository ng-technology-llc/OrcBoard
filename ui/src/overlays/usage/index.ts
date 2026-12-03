/**
 * 模型用量弹层登记（#usage，open: 'route'）
 *
 * 由 app/OverlayHost 按 #usage 挂载；关闭即回到打开它的原画面。
 */

import { defineOverlay } from '../../define/define';
import { UsageDialog } from './UsageDialog';

export default defineOverlay({
  id: 'usage',
  open: 'route',
  component: UsageDialog,
});
