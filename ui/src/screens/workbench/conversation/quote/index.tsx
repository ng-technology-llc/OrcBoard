/**
 * 工作台「引用与粘贴图片」块。工作台根用 import.meta.glob 挂载本目录的 index.tsx。
 * 引用的状态、格式和选字浮层在这里；输入框上方的引用片段和粘贴图片的输入由发送框用本目录的东西做出来。
 * 本块自己不占版面（浮层挂在页面最外层）。不变式：没有类型断言（as const 除外）。
 */

import { useBoard } from '../../../../api/board';
import { SelectionPop } from './SelectionPop';
import './quote.css';

export interface BlockProps {
  ws: string;
}

export default function Block(props: BlockProps) {
  const { data } = useBoard();
  const pane = data?.board?.projects.find((p) => p.id === props.ws)?.lead?.pane ?? '';
  if (!pane) return null;
  return <SelectionPop pane={pane} />;
}
