/**
 * 面板（ui/Sheet）的摆法，单独一个文件：调用方先算摆法、并排时只用 SideSheet，就不用为一个纯函数把 Sheet 和对话框库静态引进来（#1643）。
 *
 * 不变式：除 as const 外禁止一切类型断言。不引用任何部件。
 */

/** 面板此刻的摆法：底部升起、右侧盖在内容上、右侧和内容并排 */
export type SheetPlacement = 'bottom' | 'float' | 'side';

/** 按视口宽度和调用方要不要并排算出摆法（纯函数，单测直接测） */
export function sheetPlacement(width: number, side: boolean): SheetPlacement {
  if (width < 1024) return 'bottom';
  if (width >= 1280 && side) return 'side';
  return 'float';
}
