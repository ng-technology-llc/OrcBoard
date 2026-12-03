/**
 * 动作失败人话错误信息表
 *
 * 不变式：没有类型断言（as const 除外）。
 */

import { isKnownErrorCode, isRecord, isString, type KnownErrorCode } from '../../api/guards';

export const ERROR_CODE_MESSAGES: Record<KnownErrorCode, string> = {
  AnswerConflict: '问题已更新',
  AnswerStale: '这个问题已过期，未发送',
  HeldGone: '暂存内容已不存在',
  ReadOnly: '只读实例，不做任何动作',
  BadRequest: '请求内容无法识别',
  NotFound: '目标已不存在',
  SendRefused: '发送被拒绝',
  ServerError: '看板出错了，稍后再试',
} as const;

/**
 * 将回包或异常格式化为给用户看的一句人话。
 * 回包没有 code 或 code 不认识时，原样显示 error 的文字。
 */
export function formatErrorMessage(error: unknown, code?: string | null): string {
  if (code && isKnownErrorCode(code)) {
    return ERROR_CODE_MESSAGES[code];
  }
  if (isRecord(error) && isString(error.error)) {
    return error.error;
  }
  if (error instanceof Error) {
    return error.message;
  }
  if (typeof error === 'string') {
    return error;
  }
  return '操作失败';
}
