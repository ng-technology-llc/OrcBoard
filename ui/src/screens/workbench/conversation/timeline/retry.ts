/**
 * 把本机记下的一条话真正发给领队（POST /api/reply，每次发送恰好一个请求），并把结果写回这条的状态。
 * 第一次发送和失败后的「重试」都走这里。不变式：没有类型断言（as const 除外）。
 */

import { postJSON } from '../../../../api/client';
import { updateLocalSend } from './sendStore';
import type { LocalSend } from './sendStore';

export async function deliverSend(send: Pick<LocalSend, 'id' | 'pane' | 'text'>): Promise<boolean> {
  try {
    await postJSON('/api/reply', { pane: send.pane, text: send.text });
    updateLocalSend(send.id, { status: 'delivered', error: '' });
    return true;
  } catch (e) {
    updateLocalSend(send.id, { status: 'failed', error: e instanceof Error ? e.message : '请求失败' });
    return false;
  }
}

export async function retrySend(send: LocalSend): Promise<void> {
  updateLocalSend(send.id, { status: 'sending', error: '' });
  await deliverSend(send);
}
