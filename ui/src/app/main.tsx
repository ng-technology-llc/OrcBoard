import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import '../styles/tokens.css';
import '../styles/base.css';
import '../styles/surfaces.css';
import { restoreReloadDrafts } from '../api/version';
import { App } from './App';
import { listenServiceWorkerMessages } from './sw-messages';
import { syncPush } from './push';

// 刷新前的草稿按旧格式存在 sessionStorage 里，先于任何组件放回存储与输入框（B-shell-305）
restoreReloadDrafts();

if (typeof navigator !== 'undefined' && navigator.serviceWorker) {
  listenServiceWorkerMessages();
}

// 已允许通知的设备：页面打开时保持订阅有效（权限不是 granted 时什么都不做，#2556）
void syncPush();

const container = document.getElementById('root');
if (!container) {
  throw new Error('Root element not found');
}

const root = createRoot(container);
root.render(
  <StrictMode>
    <App />
  </StrictMode>,
);
