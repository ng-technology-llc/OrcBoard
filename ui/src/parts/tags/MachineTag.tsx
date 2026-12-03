/**
 * 机器名标签（#2616）：远程 agent 的名字后面写它所在的机器名（machine 原样，如 host-a）。
 *
 * - 行里 remote 为真才画；本机行（没有 remote 键）什么都不画，显示逐像素不变。
 * - title「在 <机器> 上」；所在机器连不上（machine_offline）时标签变灰，title「<机器> 连不上，最后连上 <相对时间>」，
 *   相对时间用 model/time.ts 的 ago()。
 * - 窄屏里机器名太长时省略号截断（tags.css 的 .mtag），名字不让位。
 * 不变式：没有类型断言（as const 除外）。
 */

import { ago, type TimeInput } from '../../model/time';
import { Text } from '../Text';
import './tags.css';

/** 标签只读行里的这几个键（看板 Agent、工人一行的入参都结构兼容） */
export interface MachineTagRow {
  remote?: boolean | null;
  machine?: string | null;
  machine_offline?: boolean | null;
  machine_last_ok_at?: string | null;
}

export interface MachineTagProps {
  row: MachineTagRow | null | undefined;
  /** 「现在」，默认当前时间（测试可钉住） */
  now?: TimeInput;
}

/**
 * 从任意一行里取标签要的几个键（行的类型里没写这几个键时用，例如 model/progress.ts 的精简 Agent）；
 * 不是远程行返回 null。
 */
export function machineTagRowOf(row: object | null | undefined): MachineTagRow | null {
  if (!row || !('remote' in row) || row.remote !== true) return null;
  if (!('machine' in row) || typeof row.machine !== 'string') return null;
  const offline = 'machine_offline' in row && row.machine_offline === true;
  const lastOk = 'machine_last_ok_at' in row && typeof row.machine_last_ok_at === 'string' ? row.machine_last_ok_at : null;
  return { remote: true, machine: row.machine, machine_offline: offline, machine_last_ok_at: lastOk };
}

/** 标签的悬停提示；不是远程行返回 null */
export function machineTagTitle(row: MachineTagRow | null | undefined, now?: TimeInput): string | null {
  if (!row?.remote || !row.machine) return null;
  if (!row.machine_offline) return `在 ${row.machine} 上`;
  const when = row.machine_last_ok_at ? ago(row.machine_last_ok_at, now ?? Date.now()) : '';
  return when
    ? `${row.machine} 连不上，最后连上 ${when}` // copy-ok: 单子原文（#2616，同 #2613）
    : `${row.machine} 连不上`; // copy-ok: 单子原文（#2616）
}

export function MachineTag({ row, now }: MachineTagProps) {
  const title = machineTagTitle(row, now);
  if (title === null || !row?.machine) return null;
  return (
    <span
      className="mtag"
      data-testid="machine-tag"
      data-offline={row.machine_offline ? 'true' : undefined}
      title={title}
    >
      <Text>{row.machine}</Text>
    </span>
  );
}

export default MachineTag;
