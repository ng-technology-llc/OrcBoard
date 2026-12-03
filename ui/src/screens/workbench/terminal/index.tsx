import React, { useMemo, useRef, useCallback } from 'react';
import { useBoard } from '../../../api/board';
import type { DialogData, TerminalBlockProps } from './types';
import { lazyScreen } from '../../../ui/lazy-screen';
import type { DialogCardProps } from './DialogCard';
import type { BlockedTerminalNoticeProps } from './BlockedTerminalNotice';
import type { LiveScreenProps } from './LiveScreen';
import { useTerminalPeek } from './useTerminalPeek';
import './terminal.css';

// 三块只在各自的状态下才画（有选项的题、被挡住、实况有字），平时整块不渲染：挪出首屏按需加载（#1244 同款），第一次要画时才下载
const DialogCard = lazyScreen<DialogCardProps>(() => import('./DialogCard').then((mod) => ({ default: mod.DialogCard })), {
  placeholder: null,
  sync: true,
});
const BlockedTerminalNotice = lazyScreen<BlockedTerminalNoticeProps>(
  () => import('./BlockedTerminalNotice').then((mod) => ({ default: mod.BlockedTerminalNotice })),
  { placeholder: null, sync: true },
);
const LiveScreen = lazyScreen<LiveScreenProps>(() => import('./LiveScreen').then((mod) => ({ default: mod.LiveScreen })), {
  placeholder: null,
  sync: true,
});

export interface TerminalLeadData {
  pane: string;
  status: string;
  dialog?: DialogData | null;
  last_exchange?: {
    you?: { text: string; at: string };
    lead?: { text: string; at: string } | null;
  } | null;
}

export interface ExtendedTerminalBlockProps extends TerminalBlockProps {
  lead?: TerminalLeadData | null;
  initialLiveText?: string;
}

export function TerminalBlock({
  ws,
  disabled = false,
  lead: explicitLead,
  initialLiveText,
}: ExtendedTerminalBlockProps): React.JSX.Element | null {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const { data, isDisconnected } = useBoard();

  const isActuallyDisabled = disabled || isDisconnected;

  const currentProject = useMemo(() => {
    const projects = data?.board?.projects;
    if (!projects || projects.length === 0) return null;
    return projects.find((p) => p.id === ws) || projects[0] || null;
  }, [data?.board?.projects, ws]);

  const activeLead: TerminalLeadData | null = useMemo(() => {
    if (explicitLead !== undefined) {
      return explicitLead;
    }
    const lead = currentProject?.lead;
    if (!lead) return null;
    return {
      pane: lead.pane,
      status: lead.status,
      dialog: lead.dialog,
      last_exchange: lead.last_exchange,
    };
  }, [explicitLead, currentProject?.lead]);

  const pane = activeLead?.pane || '';
  const status = activeLead?.status || 'idle';
  const hasFinishedReply = Boolean(activeLead?.last_exchange?.lead?.text);

  const { liveText: polledLiveText, isWorking } = useTerminalPeek(pane, status, {
    enabled: Boolean(pane),
    replyArrived: hasFinishedReply,
    sentAt: activeLead?.last_exchange?.you?.at,
  });

  const liveText = initialLiveText !== undefined ? initialLiveText : polledLiveText;

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>): void => {
      if (e.key === 'Escape') {
        if (containerRef.current) {
          containerRef.current.focus();
        }
      }
    },
    [],
  );

  const dialog = activeLead?.dialog;
  const isBlockedWithoutOptions =
    status === 'blocked' && (!dialog || !dialog.options || dialog.options.length === 0);
  const hasDialogCard = Boolean(dialog && dialog.options && dialog.options.length > 0);
  // 实况框只在有输出时才画（#1424）：读屏还没回来、或回复已到停止读屏时，liveText 是空的，画出来就是空框
  const showLive = isWorking && liveText.trim() !== '';
  // 四样都没有时整块不渲染：空挂点仍占着栏距，对话区和发送框之间就多出一道缝（B-workbench-540/541）
  if (!hasDialogCard && !isBlockedWithoutOptions && !showLive) return null;

  return (
    <div
      ref={containerRef}
      className="terminal-block"
      data-testid="terminal-block"
      tabIndex={-1}
      onKeyDown={handleKeyDown}
      style={{ outline: 'none' }}
    >
      {dialog && dialog.options && dialog.options.length > 0 && (
        <DialogCard
          pane={pane}
          dialog={dialog}
          disabled={isActuallyDisabled}
        />
      )}

      {isBlockedWithoutOptions && (
        <BlockedTerminalNotice
          pane={pane}
          disabled={isActuallyDisabled}
        />
      )}

      {showLive && (
        <LiveScreen
          pane={pane}
          text={liveText}
          isWorking={isWorking}
        />
      )}
    </div>
  );
}

export default function Block(props: {
  ws: string;
  disabled?: boolean;
}): React.JSX.Element {
  return <TerminalBlock ws={props.ws} disabled={props.disabled} />;
}
