/**
 * 模型设置弹层登记（#models，open: 'route'）
 *
 * 由 app/OverlayHost 按 #models 挂载；关闭即回到打开它的原画面。
 */

import { defineOverlay } from '../../define/define';
import { ModelsDialog } from './ModelsDialog';

export default defineOverlay({
  id: 'models',
  open: 'route',
  component: ModelsDialog,
});
