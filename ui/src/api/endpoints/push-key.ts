/**
 * 网页推送公钥接口（GET /api/push/key，#2556）
 *
 * 契约定义：docs/contract/schemas/endpoints/push-key.schema.json。
 * 只在点「开启通知」和页面打开时重订用（ui/src/app/push.ts），不缓存、不轮询。
 * 不变式：没有类型断言（as const 除外）。
 */

import { getJSON, type RequestOptions } from '../client';
import type { ApiPushKey } from '../gen/endpoints/push-key';

/** 看板的 VAPID 公钥（base64url）；看板没配密钥时 public_key 为 null */
export async function fetchPushKey(options?: RequestOptions): Promise<ApiPushKey> {
  return getJSON<ApiPushKey>('/api/push/key', options);
}
