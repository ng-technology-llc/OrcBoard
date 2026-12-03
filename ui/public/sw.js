/* Service Worker for OrcBoard notifications. No request interception or caching. */

const DEFAULT_TITLE = '看板';
const DEFAULT_BODY = '有事项待你处理';
const DEFAULT_URL = '/#inbox';
const NOTIFICATION_ICON = '/icons/icon-192.png';

function normalizeTargetUrl(raw) {
  return typeof raw === 'string' && raw.startsWith('/#') ? raw : DEFAULT_URL;
}

function parsePushPayload(data) {
  if (!data) {
    return { title: DEFAULT_TITLE, body: DEFAULT_BODY, url: DEFAULT_URL };
  }
  let parsed;
  try {
    parsed = data.json();
  } catch {
    return { title: DEFAULT_TITLE, body: DEFAULT_BODY, url: DEFAULT_URL };
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { title: DEFAULT_TITLE, body: DEFAULT_BODY, url: DEFAULT_URL };
  }
  const title = typeof parsed.title === 'string' && parsed.title ? parsed.title : DEFAULT_TITLE;
  const body = typeof parsed.body === 'string' && parsed.body ? parsed.body : DEFAULT_BODY;
  const url = normalizeTargetUrl(parsed.url);
  return { title, body, url };
}

async function openNotificationTarget(targetUrl) {
  const targetHash = targetUrl.slice(1);
  const windowClients = await self.clients.matchAll({
    type: 'window',
    includeUncontrolled: true,
  });
  const client = windowClients.find((c) => c.focused) || windowClients[0];
  if (client) {
    try {
      await client.focus();
    } catch {
      // Proceed to message the window even if focus is declined by the host.
    }
    client.postMessage({ type: 'open', hash: targetHash });
    return;
  }
  await self.clients.openWindow(targetUrl);
}

self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
  const payload = parsePushPayload(event.data);
  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      icon: NOTIFICATION_ICON,
      badge: NOTIFICATION_ICON,
      data: { url: payload.url },
    }),
  );
});

self.addEventListener('notificationclick', (event) => {
  if (event.notification && typeof event.notification.close === 'function') {
    event.notification.close();
  }
  const data = event.notification && event.notification.data;
  const rawUrl = data && typeof data === 'object' ? data.url : undefined;
  const targetUrl = normalizeTargetUrl(rawUrl);
  event.waitUntil(openNotificationTarget(targetUrl));
});
