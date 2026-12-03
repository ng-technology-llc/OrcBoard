/**
 * 本设备的网页推送（#2556）：实现在 api/push-device.ts（首页那一行也要用，画面不许引用 app/），这里原样转出，
 * 给页面入口 main.tsx 调 syncPush()。
 * 不变式：除 as const 外禁止一切类型断言。
 */

export { enablePush, isAutomated, pushState, syncPush } from '../api/push-device';
export type { EnableResult, PushState } from '../api/push-device';
