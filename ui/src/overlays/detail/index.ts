/**
 * 详情侧栏弹层登记：`open: 'route'`，由路由或 openOverlay('detail', {...}) 打开。
 * 目标写在地址的 `detail` 参数里（task:<编号> 或 worker:<窗格>）。
 */
import { defineOverlay } from '../../define/define';
import { DetailOverlay } from './DetailOverlay';

export const detailOverlay = defineOverlay({
  id: 'detail',
  open: 'route',
  component: DetailOverlay,
});

export default detailOverlay;
