/**
 * 自定义地址（直连）的保存：POST /api/models，请求体 { direct: { url, model, timeout } }
 *
 * 契约：docs/contract/schemas/actions/models.schema.json 的 $defs.direct_body。回包形状同 GET /api/models，
 * 清空地址那次另带 direct_reverted（退回默认模型的用途）。没有密钥字段：密钥只在终端里放，面板只显示有没有。
 * 不变式：没有类型断言（as const 除外）。
 */

import { postJSON, type RequestOptions } from '../../api/client';
import type { ApiModels } from '../../api/gen/endpoints/models';
import type { DirectSaveBody } from './modelsText';

export async function saveDirect(body: DirectSaveBody, options?: RequestOptions): Promise<ApiModels> {
  return postJSON<ApiModels>('/api/models', body, options);
}
