import React, { useState, useCallback } from 'react';
import { answerDialogAction } from '../../../actions/answer-dialog';
import { Text } from '../../../parts/Text';
import { AskCard } from '../../../cards/ask/AskCard';
import type { DialogData } from './types';
import './terminal-dialog.css';

/** 钩子题（lead.dialog.source 为 hook）：终端页签里也用答题卡的同一个部件（#1383） */
function isHookDialog(dialog: unknown): boolean {
  return typeof dialog === 'object' && dialog !== null && 'source' in dialog && dialog.source === 'hook';
}

export interface DialogCardProps {
  pane: string;
  dialog: DialogData;
  disabled?: boolean;
  onAnswer?: (optionIndex: number) => void;
}

export function DialogCard({
  pane,
  dialog,
  disabled = false,
  onAnswer,
}: DialogCardProps): React.JSX.Element {
  const [pendingIndex, setPendingIndex] = useState<number | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const handleAnswer = useCallback(
    async (index: number): Promise<void> => {
      if (disabled || pendingIndex !== null) return;
      setPendingIndex(index);
      setErrorMessage(null);

      try {
        if (answerDialogAction.run) {
          await answerDialogAction.run({
            pane,
            tool_id: dialog.tool_id,
            option: index,
          });
        }
        onAnswer?.(index);
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        setErrorMessage(message);
      } finally {
        setPendingIndex(null);
      }
    },
    [disabled, pendingIndex, pane, dialog.tool_id, onAnswer],
  );

  // 钩子题：同一张答题卡，终端里不写「打开终端」；非钩子题照旧
  if (isHookDialog(dialog)) {
    return <AskCard dialog={dialog} pane={pane} offline={disabled} inTerminal />;
  }

  return (
    <div
      className="terminal-dialog-card lead-answer-card"
      data-testid="terminal-dialog-card"
      role="region"
      aria-label="领队终端对话框选择题"
    >
      <div className="terminal-dialog-question" data-testid="dialog-question">
        <Text>{dialog.question}</Text>
      </div>
      <div className="terminal-dialog-options">
        {dialog.options.map((opt, index) => {
          const isPending = pendingIndex === index;
          return (
            <button
              key={opt.label}
              type="button"
              className={`terminal-dialog-option${isPending ? ' is-pending' : ''}`}
              data-dialog-option={index}
              data-tool={dialog.tool_id}
              disabled={disabled || pendingIndex !== null}
              onClick={() => {
                void handleAnswer(index);
              }}
            >
              <span className="terminal-dialog-option-label">
                <Text>{opt.label}</Text>
              </span>
              <span className="terminal-dialog-option-desc">
                <Text>{opt.description}</Text>
              </span>
            </button>
          );
        })}
      </div>
      {errorMessage && (
        <div className="terminal-dialog-error" role="alert">
          {errorMessage}
        </div>
      )}
    </div>
  );
}
