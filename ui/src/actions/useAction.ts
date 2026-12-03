/**
 * 动作执行 Hook
 *
 * 调动作、管进行中和失败、断线时停用。
 * 450 毫秒内同一块的点击不生效。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useRef, useState } from 'react';
import type { ActionDefinition } from '../define/define';
import { ApiError } from '../api/client';
import { isRecord, isString, type KnownErrorCode } from '../api/guards';
import { formatErrorMessage } from '../ui/feedback/messages';
import type { DeviceInfo } from './types';

export interface UseActionOptions<TParams = unknown, TResult = unknown> {
  onSuccess?: (data: TResult, params: TParams) => void;
  onError?: (error: Error, code?: KnownErrorCode | string) => void;
  isOffline?: boolean;
  device?: DeviceInfo | null;
  cooldownMs?: number;
}

export interface UseActionResult<TParams, TResult> {
  run: (params: TParams) => Promise<TResult | undefined>;
  isLoading: boolean;
  isPending: boolean;
  error: Error | null;
  errorCode: KnownErrorCode | string | null;
  errorMessage: string | null;
  disabled: boolean;
  disabledReason: string | null;
  reset: () => void;
}

export const DEFAULT_ACTION_COOLDOWN_MS = 450;

export function useAction<TParams = unknown, TResult = unknown>(
  action: ActionDefinition<TParams, TResult>,
  options?: UseActionOptions<TParams, TResult>,
): UseActionResult<TParams, TResult> {
  const [isLoading, setIsLoading] = useState<boolean>(false);
  const [error, setError] = useState<Error | null>(null);
  const [errorCode, setErrorCode] = useState<KnownErrorCode | string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const lastRunAtRef = useRef<number>(0);
  const cooldownMs = options?.cooldownMs ?? DEFAULT_ACTION_COOLDOWN_MS;

  const isOffline = Boolean(
    options?.isOffline ??
      (typeof navigator !== 'undefined' && navigator.onLine === false),
  );

  let disabled = false;
  let disabledReason: string | null = null;

  if (isOffline) {
    disabled = true;
    disabledReason = action.sends
      ? '无法连接看板服务，暂不能发送'
      : '无法连接看板服务，暂不能操作';
  } else if (action.canRun && !action.canRun(options?.device)) {
    disabled = true;
    disabledReason = '请在电脑上操作';
  }

  const reset = useCallback(() => {
    setIsLoading(false);
    setError(null);
    setErrorCode(null);
    setErrorMessage(null);
  }, []);

  const run = useCallback(
    async (params: TParams): Promise<TResult | undefined> => {
      const now = Date.now();
      if (now - lastRunAtRef.current < cooldownMs) {
        return undefined;
      }
      lastRunAtRef.current = now;

      if (disabled) {
        return undefined;
      }

      setIsLoading(true);
      setError(null);
      setErrorCode(null);
      setErrorMessage(null);

      try {
        if (!action.run) {
          throw new Error('动作未定义执行逻辑');
        }
        const data = await action.run(params);
        setIsLoading(false);
        options?.onSuccess?.(data, params);
        return data;
      } catch (err) {
        setIsLoading(false);
        const errObj = err instanceof Error ? err : new Error(String(err));
        setError(errObj);

        let code: KnownErrorCode | string | null = null;
        if (err instanceof ApiError && err.code) {
          code = err.code;
        } else if (isRecord(err) && isString(err.code)) {
          code = err.code;
        }

        setErrorCode(code);
        const message = formatErrorMessage(err, code);
        setErrorMessage(message);

        options?.onError?.(errObj, code ?? undefined);
        return undefined;
      }
    },
    [action, cooldownMs, disabled, options],
  );

  return {
    run,
    isLoading,
    isPending: isLoading,
    error,
    errorCode,
    errorMessage,
    disabled,
    disabledReason,
    reset,
  };
}

export default useAction;
