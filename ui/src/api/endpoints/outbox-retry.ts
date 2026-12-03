/**
 * 发件箱「再发一次」接口
 *
 * 契约定义：docs/contract/schemas/actions/outbox-retry.schema.json（POST /api/outbox-retry）
 * 把不确定或未送达的话重新排队，生成新条目并记下原条目；同一条重复点只出一条。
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
import type { ApiOutboxRetry } from '../gen/actions/outbox-retry';

/** 与 actions/outbox-retry.schema.json 的 $defs.body 一致。 */
export interface OutboxRetryParams {
  /** 发件箱条目编号 */
  id: string;
}

export async function outboxRetry(
  params: OutboxRetryParams,
  options?: RequestOptions,
): Promise<ApiOutboxRetry> {
  return postJSON<ApiOutboxRetry>('/api/outbox-retry', params, options);
}

export function useOutboxRetry(
  options?: UseMutationOptions<ApiOutboxRetry, Error, OutboxRetryParams>,
): UseMutationResult<ApiOutboxRetry, Error, OutboxRetryParams> {
  const queryClient = useQueryClient();

  return useMutation({
    ...options,
    mutationFn: (params: OutboxRetryParams) => outboxRetry(params),
    onSuccess: (data, variables, onMutateResult, context) => {
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
      return options?.onSuccess?.(data, variables, onMutateResult, context);
    },
  });
}
