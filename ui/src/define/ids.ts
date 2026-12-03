/**
 * 画面与弹层 ID 登记表
 *
 * 规范：手写全部画面和弹层 id 的联合类型（不生成）。
 * 这是登记点：以后加画面或弹层只许在末尾加一行，不许改动已有行。
 */

export const SCREEN_IDS = [
  'shell',
  'home',
  'inbox',
  'leads',
  'workbench',
  'project',
  'issues',
  'ci',
  'roles',
] as const;

export const OVERLAY_IDS = [
  'resources',
  'models',
  'detail',
  'usage',
  'machines',
] as const;

export type ScreenId = (typeof SCREEN_IDS)[number];

export type OverlayId = (typeof OVERLAY_IDS)[number];

export type ViewId = ScreenId | OverlayId;
