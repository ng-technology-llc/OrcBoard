/**
 * 本机偏好表（登记点）
 *
 * 只在本机生效的偏好（主题 ab-theme、润色 orcboard.tidy-before-send）登记在此。
 * 加一项加一行。
 * 不变式：model/ 不碰 prefs.ts。除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import {
  STORAGE_KEYS,
  readAbTheme,
  writeAbTheme,
  readTidyBeforeSend,
  writeTidyBeforeSend,
  type AppTheme,
} from './storage';

export type Theme = AppTheme;

export interface PrefDefinition<T> {
  key: string;
  get: () => T;
  set: (val: T) => void;
  defaultValue: T;
}

export function getThemePref(): Theme {
  return readAbTheme() ?? 'light';
}

export function setThemePref(theme: Theme): void {
  writeAbTheme(theme);
}

export function getTidyPref(): boolean {
  return readTidyBeforeSend();
}

export function setTidyPref(tidy: boolean): void {
  writeTidyBeforeSend(tidy);
}

// 登记点表：加一项加一行
export const PREF_REGISTRY = {
  theme: { key: STORAGE_KEYS.AB_THEME, get: getThemePref, set: setThemePref, defaultValue: 'light' },
  tidyBeforeSend: { key: STORAGE_KEYS.TIDY_BEFORE_SEND, get: getTidyPref, set: setTidyPref, defaultValue: false },
} as const;
