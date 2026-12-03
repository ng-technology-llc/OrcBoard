/**
 * 工人一行的入参类型。字段是 board 里 Agent 的子集（结构兼容），
 * 部件只读这些字段，不认识画面。
 */

import type { AgentRole } from '../../model/agents';

/** 工人现状：工具、最新消息及各自的秒数，read_seconds 为这次读取离现在多久。 */
export interface WorkerActivity {
  tool?: string | null;
  what?: string | null;
  tool_seconds?: number | null;
  tool_running?: boolean;
  said?: string | null;
  said_seconds?: number | null;
  read_seconds?: number | null;
}

export interface WorkerRowAgent {
  /** 窗格名，打开终端用；没有窗格时不给「打开终端」 */
  pane?: string | null;
  name: string;
  status?: string;
  anomaly?: string | null;
  ended?: unknown;
  /** 在做的事，如工单标题或简述 */
  brief?: string | null;
  /** 所在工单号，有则写「#N」 */
  worker_issue?: number | null;
  role?: AgentRole | null;
  model?: string | null;
  harness?: string | null;
  cross?: boolean | null;
  /** 已持续的秒数 */
  for_seconds?: number | null;
  /** 时长起点是否精确；为 false 时时长前写「至少」（#2656），没有这个键按精确算 */
  exact?: boolean;
  activity?: WorkerActivity | null;
  /** 远程 agent 的行才有，恒为 true（#2615）；本机行没有这个键 */
  remote?: boolean;
  /** 远程 agent 所在机器名（board.machines 的 label） */
  machine?: string;
  /** 所在机器最近一次没查通：行是最后一次连上时的样子 */
  machine_offline?: boolean;
  /** 所在机器最近一次查通的时刻（UTC，Z 结尾） */
  machine_last_ok_at?: string | null;
}
