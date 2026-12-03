/**
 * 模型选择与可用模型配置接口
 *
 * 契约定义：docs/contract/schemas/endpoints/models.schema.json（GET）与 actions/models.schema.json（POST）
 * GET 查询模型配置；POST 通过 mutation 修改某项用途的模型，成功后让 GET 缓存失效重新拉取。
 * 不变式：没有类型断言（as const 除外）。
 */

import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationOptions,
  type UseMutationResult,
  type UseQueryResult,
} from '@tanstack/react-query';
import { getJSON, postJSON, type RequestOptions } from '../client';
import type { ApiModels } from '../gen/endpoints/models';
import type { ApiModels as ApiModelsUpdated } from '../gen/actions/models';

export interface UseModelsOptions {
  enabled?: boolean;
}

/** 与 actions/models.schema.json 的 $defs.body.job 枚举一致。 */
export type ModelJobType =
  | 'brief'
  | 'replies'
  | 'titles'
  | 'summaries'
  | 'tasks'
  | 'tidy'
  | 'fallback';

/** 与 actions/models.schema.json 的 $defs.body 一致。 */
export interface UpdateModelsParams {
  job: ModelJobType;
  model: string;
}

export async function fetchModels(options?: RequestOptions): Promise<ApiModels> {
  return getJSON<ApiModels>('/api/models', options);
}

export function useModels(options?: UseModelsOptions): UseQueryResult<ApiModels, Error> {
  return useQuery({
    queryKey: ['models'] as const,
    queryFn: ({ signal }) => fetchModels({ signal }),
    enabled: options?.enabled,
  });
}

export async function updateModels(
  params: UpdateModelsParams,
  options?: RequestOptions,
): Promise<ApiModelsUpdated> {
  return postJSON<ApiModelsUpdated>('/api/models', params, options);
}

export function useUpdateModels(
  options?: UseMutationOptions<ApiModelsUpdated, Error, UpdateModelsParams>,
): UseMutationResult<ApiModelsUpdated, Error, UpdateModelsParams> {
  const queryClient = useQueryClient();

  return useMutation({
    ...options,
    mutationFn: (params: UpdateModelsParams) => updateModels(params),
    onSuccess: (data, variables, onMutateResult, context) => {
      // 回包的形状与 GET 不同，不写入 GET 缓存，而是让它重新拉取。
      void queryClient.invalidateQueries({ queryKey: ['models'] as const });
      return options?.onSuccess?.(data, variables, onMutateResult, context);
    },
  });
}
