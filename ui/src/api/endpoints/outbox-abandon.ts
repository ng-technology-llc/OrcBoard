/**
 * 发件箱「不发了」接口
 *
 * 契约定义：docs/contract/schemas/actions/outbox-abandon.schema.json（POST /api/outbox-abandon）
 * 放弃不确定或未送达的话。
 * 成功后让看板缓存失效重新拉取（发件箱现状在看板的领队 held 里）。
 * 不变式：没有类型断言（as const 除外）。
 */

import {
  useMutation,
  useQueryClient,
  type UseMutationOptions,
  type UseMutationResult,
} from '@tanstack/react-query';
import { postJSON, type RequestOptions } from '../client';
import { BOARD_QUERY_KEY } from '../board';
import type { ApiOutboxAbandon } from '../gen/actions/outbox-abandon';

/** 与 actions/outbox-abandon.schema.json 的 $defs.body 一致。 */
export interface OutboxAbandonParams {
  /** 发件箱条目编号 */
  id: string;
}

export async function outboxAbandon(
  params: OutboxAbandonParams,
  options?: RequestOptions,
): Promise<ApiOutboxAbandon> {
  return postJSON<ApiOutboxAbandon>('/api/outbox-abandon', params, options);
}

export function useOutboxAbandon(
  options?: UseMutationOptions<ApiOutboxAbandon, Error, OutboxAbandonParams>,
): UseMutationResult<ApiOutboxAbandon, Error, OutboxAbandonParams> {
  const queryClient = useQueryClient();

  return useMutation({
    ...options,
    mutationFn: (params: OutboxAbandonParams) => outboxAbandon(params),
    onSuccess: (data, variables, onMutateResult, context) => {
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
      return options?.onSuccess?.(data, variables, onMutateResult, context);
    },
  });
}
