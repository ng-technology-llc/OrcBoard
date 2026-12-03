/**
 * 软键盘状态的 context。外壳（app/softKeyboard.ts 的 useSoftKeyboard，全页只调一次）提供，
 * 工作台手机页、答题卡等只读。放在最底层，各层都能引用。
 */
import { createContext, useContext } from 'react';

export interface SoftKeyboardState {
  isKeyboardUp: boolean;
  isTouch: boolean;
}

const SoftKeyboardContext = createContext<SoftKeyboardState>({ isKeyboardUp: false, isTouch: false });

export const SoftKeyboardProvider = SoftKeyboardContext.Provider;

/** 读外壳里那一个实例的状态；外壳之外（单测里单独渲染）取「键盘没弹起、非触屏」 */
export function useSoftKeyboardState(): SoftKeyboardState {
  return useContext(SoftKeyboardContext);
}
