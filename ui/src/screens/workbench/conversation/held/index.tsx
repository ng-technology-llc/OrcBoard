import React from 'react';
import HeldBlock from './HeldBlock';

export interface BlockProps {
  ws: string;
}

/**
 * 工作台「待送达、撤回、未送达」块。工作台根用 import.meta.glob 挂载本目录的 index.tsx，默认导出即块本身。
 */
export default function Block(props: BlockProps): React.JSX.Element | null {
  return <HeldBlock ws={props.ws} />;
}

export { HeldBlock };
