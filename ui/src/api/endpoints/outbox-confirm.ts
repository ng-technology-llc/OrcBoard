/**
 * 发件箱「领队收到了」接口
 *
 * 契约定义：docs/contract/schemas/actions/outbox-confirm.schema.json（POST /api/outbox-confirm）
 * Owner 确认不确定的话已送到，记已送达。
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
import type { ApiOutboxConfirm } from '../gen/actions/outbox-confirm';

/** 与 actions/outbox-confirm.schema.json 的 $defs.body 一致。 */
export interface OutboxConfirmParams {
  /** 发件箱条目编号 */
  id: string;
}

export async function outboxConfirm(
  params: OutboxConfirmParams,
  options?: RequestOptions,
): Promise<ApiOutboxConfirm> {
  return postJSON<ApiOutboxConfirm>('/api/outbox-confirm', params, options);
}

export function useOutboxConfirm(
  options?: UseMutationOptions<ApiOutboxConfirm, Error, OutboxConfirmParams>,
): UseMutationResult<ApiOutboxConfirm, Error, OutboxConfirmParams> {
  const queryClient = useQueryClient();

  return useMutation({
    ...options,
    mutationFn: (params: OutboxConfirmParams) => outboxConfirm(params),
    onSuccess: (data, variables, onMutateResult, context) => {
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
      return options?.onSuccess?.(data, variables, onMutateResult, context);
    },
  });
}
