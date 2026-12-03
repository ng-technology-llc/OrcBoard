/**
 * 字段提取辅助函数（无类型断言，纯函数）
 * 不变式：除 as const 外没有类型断言。
 */

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

export function strField(item: object, name: string): string | null {
  if (!(name in item)) return null;
  const value: unknown = Object.getOwnPropertyDescriptor(item, name)?.value;
  return typeof value === 'string' && value.length > 0 ? value : null;
}

export function numField(item: object, name: string): number | null {
  if (!(name in item)) return null;
  const value: unknown = Object.getOwnPropertyDescriptor(item, name)?.value;
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

export function boolField(item: object, name: string): boolean {
  if (!(name in item)) return false;
  return Object.getOwnPropertyDescriptor(item, name)?.value === true;
}
