/**
 * 读看板对象里可能多出来的字段（格式说明没写、假数据或新后台才有的）：不用类型断言，按名字取、按类型筛。
 */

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

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}
