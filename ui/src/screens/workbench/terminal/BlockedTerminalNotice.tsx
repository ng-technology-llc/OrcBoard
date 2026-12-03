import React, { useState, useCallback } from 'react';
import { focusAction } from '../../../actions/focus';
import './terminal-dialog.css';

export interface BlockedTerminalNoticeProps {
  pane: string;
  disabled?: boolean;
  onFocusTerminal?: () => void;
}

export function BlockedTerminalNotice({
  pane,
  disabled = false,
  onFocusTerminal,
}: BlockedTerminalNoticeProps): React.JSX.Element {
  const [isFocusing, setIsFocusing] = useState<boolean>(false);

  const handleGotoTerminal = useCallback(async (): Promise<void> => {
    if (disabled || isFocusing) return;
    setIsFocusing(true);
    try {
      if (focusAction.run) {
        await focusAction.run({ pane });
      }
      onFocusTerminal?.();
    } finally {
      setIsFocusing(false);
    }
  }, [disabled, isFocusing, pane, onFocusTerminal]);

  return (
    <div
      className="terminal-blocked-notice lp-compose-wait"
      data-testid="terminal-blocked-notice"
      role="region"
      aria-label="终端等待按键提示"
    >
      <div className="terminal-blocked-text" data-testid="terminal-blocked-text">
        它在等你在终端里按键，这里暂时不能发话。{/* copy-ok: issue 909 验收要求提示原句 */}
      </div>
      <div className="terminal-blocked-actions">
        <button
          type="button"
          className="btn-goto-terminal"
          data-focus={pane}
          data-action="goto-terminal"
          disabled={disabled || isFocusing}
          onClick={() => {
            void handleGotoTerminal();
          }}
        >
          打开终端
        </button>
        <button
          type="button"
          className="btn-let-lead-handle"
          disabled={true}
          aria-disabled="true"
        >
          转给领队
        </button>
      </div>
    </div>
  );
}
