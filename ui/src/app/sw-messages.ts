/**
 * 接收 service worker 发来的页面跳转消息，把地址栏 hash 切到对应卡片。
 *
 * 规范：只认 {type: 'open', hash} 且 hash 为以 '#' 开头的字符串；其余消息一律忽略。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

const registeredContainers = new WeakSet<object>();

function extractOpenHash(data: unknown): string | null {
  if (typeof data !== 'object' || data === null) return null;
  if (!('type' in data) || !('hash' in data)) return null;
  if (data.type !== 'open') return null;
  if (typeof data.hash !== 'string' || !data.hash.startsWith('#')) return null;
  return data.hash;
}

/** 在 navigator.serviceWorker 上挂消息监听，只响应合法的 open 跳转消息。 */
export function listenServiceWorkerMessages(): () => void {
  if (typeof navigator === 'undefined' || !navigator.serviceWorker) {
    return () => {};
  }
  const container = navigator.serviceWorker;
  if (registeredContainers.has(container)) {
    return () => {};
  }

  const handleMessage = (event: MessageEvent): void => {
    const data: unknown = event.data;
    const hash = extractOpenHash(data);
    if (hash !== null && typeof window !== 'undefined') {
      window.location.hash = hash;
    }
  };

  registeredContainers.add(container);
  container.addEventListener('message', handleMessage);
  if (typeof container.startMessages === 'function') {
    container.startMessages();
  }

  return () => {
    container.removeEventListener('message', handleMessage);
    registeredContainers.delete(container);
  };
}
