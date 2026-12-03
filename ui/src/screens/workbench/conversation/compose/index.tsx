/**
 * 工作台「发送框」块。工作台根用 import.meta.glob 挂载本目录的 index.tsx。
 * 读看板里 ws 对应项目的领队；没有领队就不渲染。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useBoard } from '../../../../api/board';
import { Compose } from './Compose';

export interface BlockProps {
  ws: string;
}

export default function Block(props: BlockProps) {
  const { data, isDisconnected } = useBoard();
  const lead = data?.board?.projects.find((p) => p.id === props.ws)?.lead ?? null;
  if (!lead || !lead.pane) return null;
  // 领队在终端里等按键、又没有选项可点：这里不能发话，不显示输入框（等按键的提示和「打开终端」在终端块里）
  if (lead.status === 'blocked' && (lead.dialog?.options?.length ?? 0) === 0) return null;
  return <Compose key={lead.pane} lead={lead} offline={isDisconnected} />;
}
