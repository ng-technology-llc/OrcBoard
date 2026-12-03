/**
 * 本设备的网页推送：能不能开、开启、页面打开时保持订阅有效（#2556）。
 *
 * 放在 api/：首页那一行（screens/home/PushBanner.tsx）和页面入口（app/main.tsx 经 app/push.ts）都要用，
 * 画面不许引用 app/（依赖方向 app → screens）。app/push.ts 原样转出这里的导出。
 *
 * 规范：docs/design/home.md「开启通知那一行」、docs/web-push.md「怎么开、怎么关」。
 * - pushState()：iPhone/iPad 不是从主屏图标打开 → 'needs-home-screen'（iOS 只在主屏打开时有 PushManager）；
 *   缺 serviceWorker / PushManager / Notification → 'unsupported'；其余按通知权限：default 'off'、granted 'on'、denied 'blocked'。
 * - enablePush()：只由点按调用，第一步就是 Notification.requestPermission()（iOS 要求在点按里发起）。
 *   允许后注册 /sw.js，等 worker 激活（navigator.serviceWorker.ready）再订阅，只用看板给的那把公钥。
 * - syncPush()：页面打开时跑一次；权限不是 granted 什么都不做（不注册 service worker、不发请求）。
 *   订阅丢了重订，在的也再交一次给后台（后台按设备去重），公钥变了先退订再重订。
 * - navigator.webdriver 为真（自动化测试）时 syncPush() 不跑，首页那一行也不画（见 PushBanner.tsx）。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import { ApiError } from './client';
import { fetchPushKey } from './endpoints/push-key';
import { pushSubscribeAction } from '../actions/push-subscribe';
import type { PushSubscribeParams } from '../actions/push-subscribe';

export type PushState = 'unsupported' | 'needs-home-screen' | 'off' | 'on' | 'blocked';

/** enablePush() 的结果：已开启、看板没配公钥、用户拒绝了权限、只读实例（订阅请求回 403） */
export type EnableResult = 'on' | 'no-key' | 'denied' | 'readonly';

const SW_URL = '/sw.js';
const SW_SCOPE = '/';

function isIOS(): boolean {
  const ua = navigator.userAgent;
  if (/iPhone|iPad|iPod/.test(ua)) return true;
  // iPadOS 默认用桌面版 UA：Macintosh 加触屏
  return /Macintosh/.test(ua) && navigator.maxTouchPoints > 1;
}

function isStandalone(): boolean {
  if ('standalone' in navigator && navigator.standalone === true) return true;
  return typeof window.matchMedia === 'function' && window.matchMedia('(display-mode: standalone)').matches;
}

function hasPushApis(): boolean {
  return (
    typeof navigator !== 'undefined' &&
    Boolean(navigator.serviceWorker) &&
    typeof PushManager !== 'undefined' &&
    typeof Notification !== 'undefined'
  );
}

/** 是否在自动化测试里（Playwright 等）：这时不重订、不画开启那一行 */
export function isAutomated(): boolean {
  return typeof navigator !== 'undefined' && navigator.webdriver === true;
}

export function pushState(): PushState {
  if (typeof navigator === 'undefined' || typeof window === 'undefined') return 'unsupported';
  if (isIOS() && !isStandalone()) return 'needs-home-screen';
  if (!hasPushApis()) return 'unsupported';
  const perm = Notification.permission;
  if (perm === 'granted') return 'on';
  if (perm === 'denied') return 'blocked';
  return 'off';
}

function bytesOfBase64url(b64url: string): Uint8Array<ArrayBuffer> {
  const b64 = b64url.replace(/-/g, '+').replace(/_/g, '/');
  const bin = atob(b64 + '='.repeat((4 - (b64.length % 4)) % 4));
  const out = new Uint8Array(new ArrayBuffer(bin.length));
  for (let i = 0; i < bin.length; i += 1) out[i] = bin.charCodeAt(i);
  return out;
}

/** 订阅里记的公钥统一成 base64url（不带 =）；取不到时为 null */
function base64urlOf(key: unknown): string | null {
  if (typeof key === 'string') return key.replace(/=+$/, '');
  let bytes: Uint8Array | null = null;
  if (key instanceof ArrayBuffer) bytes = new Uint8Array(key);
  else if (ArrayBuffer.isView(key)) bytes = new Uint8Array(key.buffer, key.byteOffset, key.byteLength);
  if (!bytes) return null;
  let bin = '';
  bytes.forEach((b) => {
    bin += String.fromCharCode(b);
  });
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null;
}

/** 照契约只取 endpoint 和两把钥匙（toJSON() 里的 expirationTime 不交给后台） */
function bodyOf(sub: PushSubscription): PushSubscribeParams {
  const raw: unknown = sub.toJSON();
  const keys = isRecord(raw) && isRecord(raw.keys) ? raw.keys : {};
  const endpoint = isRecord(raw) && typeof raw.endpoint === 'string' ? raw.endpoint : sub.endpoint;
  const { p256dh, auth } = keys;
  if (typeof endpoint !== 'string' || typeof p256dh !== 'string' || typeof auth !== 'string') {
    throw new Error('推送订阅缺少 endpoint 或钥匙');
  }
  return { subscription: { endpoint, keys: { p256dh, auth } } };
}

async function hand(sub: PushSubscription): Promise<void> {
  if (!pushSubscribeAction.run) return;
  await pushSubscribeAction.run(bodyOf(sub));
}

/** 注册 /sw.js 并等 worker 激活：register() 返回时可能还在安装，这时订阅会失败 */
async function activeRegistration(): Promise<ServiceWorkerRegistration> {
  await navigator.serviceWorker.register(SW_URL, { scope: SW_SCOPE });
  return navigator.serviceWorker.ready;
}

function subscribeWith(reg: ServiceWorkerRegistration, key: string): Promise<PushSubscription> {
  return reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytesOfBase64url(key) });
}

/** 点「开启通知」：请求权限 → 注册并等激活 → 取公钥 → 订阅 → 交给后台 */
export async function enablePush(): Promise<EnableResult> {
  const perm = await Notification.requestPermission();
  if (perm !== 'granted') return 'denied';
  const reg = await activeRegistration();
  const { public_key: key } = await fetchPushKey();
  if (!key) return 'no-key';
  const sub = await subscribeWith(reg, key);
  try {
    await hand(sub);
  } catch (err) {
    if (err instanceof ApiError && err.status === 403) return 'readonly';
    throw err;
  }
  return 'on';
}

/** 页面打开时：权限已是 granted 才跑，保持本设备的订阅在后台有效 */
export async function syncPush(): Promise<void> {
  if (isAutomated()) return;
  if (pushState() !== 'on') return;
  try {
    const reg = await activeRegistration();
    const { public_key: key } = await fetchPushKey();
    if (!key) return;
    let sub = await reg.pushManager.getSubscription();
    if (sub) {
      const had = base64urlOf(sub.options.applicationServerKey);
      if (had !== null && had !== key.replace(/=+$/, '')) {
        await sub.unsubscribe();
        sub = null;
      }
    }
    if (!sub) sub = await subscribeWith(reg, key);
    await hand(sub);
  } catch {
    // 页面打开时的重订失败不打扰：下次打开页面再试
  }
}
