/**
 * 网络请求客户端
 *
 * 提供 getJSON / postJSON，支持超时、中止信号、结构化错误处理。
 * 错误按回包的 code 分，不比中文字符串。
 * 不变式：没有类型断言（as const 除外）。
 */

import { isErrorBody, isKnownErrorCode, type KnownErrorCode } from './guards';

export class TimeoutError extends Error {
  constructor(message = '请求超时') {
    super(message);
    this.name = 'TimeoutError';
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly code?: KnownErrorCode;

  constructor(status: number, message: string, code?: KnownErrorCode) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

export interface RequestOptions {
  timeoutMs?: number;
  signal?: AbortSignal;
  headers?: Record<string, string>;
}

const DEFAULT_TIMEOUT_MS = 10000;

function setupTimeoutSignal(
  timeoutMs: number,
  callerSignal?: AbortSignal,
): { signal: AbortSignal; cleanup: () => void } {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | null = null;

  if (timeoutMs > 0) {
    timer = setTimeout(() => {
      controller.abort(new TimeoutError(`请求超时（${timeoutMs}ms）`));
    }, timeoutMs);
  }

  if (callerSignal) {
    if (callerSignal.aborted) {
      controller.abort(callerSignal.reason);
    } else {
      callerSignal.addEventListener(
        'abort',
        () => {
          controller.abort(callerSignal.reason);
        },
        { once: true },
      );
    }
  }

  const cleanup = () => {
    if (timer !== null) {
      clearTimeout(timer);
    }
  };

  return { signal: controller.signal, cleanup };
}

async function handleResponseError(res: Response): Promise<never> {
  let body: unknown = null;
  try {
    body = await res.json();
  } catch {
    // 非 JSON 回包
  }

  if (isErrorBody(body)) {
    const code = 'code' in body && isKnownErrorCode(body.code) ? body.code : undefined;
    throw new ApiError(res.status, body.error, code);
  }

  throw new ApiError(res.status, res.statusText || `HTTP ${res.status}`);
}

function handleFetchError(err: unknown, signal: AbortSignal, callerSignal?: AbortSignal): never {
  if (signal.aborted) {
    if (signal.reason instanceof TimeoutError) {
      throw signal.reason;
    }
    if (callerSignal?.aborted) {
      if (callerSignal.reason instanceof Error) {
        throw callerSignal.reason;
      }
      throw new Error(String(callerSignal.reason || '已取消'));
    }
    throw new TimeoutError('请求超时');
  }
  if (err instanceof Error) {
    throw err;
  }
  throw new Error(String(err));
}

export async function getJSON<T>(url: string, options?: RequestOptions): Promise<T> {
  const timeoutMs = options?.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const { signal, cleanup } = setupTimeoutSignal(timeoutMs, options?.signal);

  try {
    const res = await fetch(url, {
      method: 'GET',
      headers: {
        Accept: 'application/json',
        ...options?.headers,
      },
      signal,
    });

    if (!res.ok) {
      await handleResponseError(res);
    }

    const data: T = await res.json();
    return data;
  } catch (err) {
    return handleFetchError(err, signal, options?.signal);
  } finally {
    cleanup();
  }
}

export async function postJSON<T>(
  url: string,
  body?: unknown,
  options?: RequestOptions,
): Promise<T> {
  const timeoutMs = options?.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const { signal, cleanup } = setupTimeoutSignal(timeoutMs, options?.signal);

  try {
    const res = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        ...options?.headers,
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal,
    });

    if (!res.ok) {
      await handleResponseError(res);
    }

    const data: T = await res.json();
    return data;
  } catch (err) {
    return handleFetchError(err, signal, options?.signal);
  } finally {
    cleanup();
  }
}
