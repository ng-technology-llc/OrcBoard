/**
 * 工作台根给各块的「工人和需求」面板通道（#1645）：宽屏页头「⋯」里的「领队设置」要打开面板并切到「领队」段。
 * 面板开关、当前段都在工作台根（Workbench.tsx）里管，块只经这个通道说话，不互相引用。
 * 不在工作台里（没有根给的通道）时取到 null，调用方不放这一项。
 * 不变式：除 as const 外没有类型断言。
 */

import { createContext, useContext } from 'react';
import type { PanelSegment } from './panel/model';

export interface WorkbenchPanelControl {
  /** 打开面板并切到这一段（面板已开着就只切段） */
  openPanel: (segment: PanelSegment) => void;
}

export const WorkbenchPanelContext = createContext<WorkbenchPanelControl | null>(null);

export function useWorkbenchPanel(): WorkbenchPanelControl | null {
  return useContext(WorkbenchPanelContext);
}
