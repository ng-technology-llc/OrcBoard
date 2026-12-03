/**
 * 「异常自动转交领队」开关
 *
 * 依据：docs/design/lead-desk.md（页头右边的开关）、docs/design/shell.md。
 * 放在 parts/：领队列表（screens/leads）和工作台页头「设置 ▾」（screens/workbench）共用，画面目录之间不互相引用。
 * - 看板没有 auto_notify 段时整个开关不显示；
 * - 远程访问时（board.access.remote === true）和本机画同一个开关、一样能切（#2604）；
 * - 断线时停用，停用原因取动作的 disabledReason，由部件在开关下面写 15 灰小字（两种排法都只写这一处）；
 * - 成功不弹任何东西，开关原位变化；失败写在开关下面。
 * - `layout="row"`（#1653，领队列表页底「设置」组）：画成公共开关行 .switch-row（文字在左、开关在右、整行 44 高、
 *   点文字也能切）；开关本身就表明开着还是关着，不再另写「已关」。默认的 `inline` 照旧，工作台「设置 ▾」和面板「领队」段用。
 *
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useState } from 'react';
import type { Board } from '../api/types';
import { autoNotifyAction } from '../actions/auto-notify';
import { useAction } from '../actions/useAction';
import { Text } from './Text';
import './AutoNotifySwitch.css';

/** 看板里「自动通知」的开关值；没有 auto_notify 段返回 null（整个开关不显示） */
function autoNotifyEnabled(board: Board | undefined): boolean | null {
  const raw: unknown = board?.board?.auto_notify;
  if (typeof raw !== 'object' || raw === null) return null;
  const enabled: unknown = Reflect.get(raw, 'enabled');
  return typeof enabled === 'boolean' ? enabled : true;
}

export interface AutoNotifySwitchProps {
  board: Board | undefined;
  isDisconnected: boolean;
  /** 画法：`inline` 是勾选框在前的一行（默认，工作台用）；`row` 是分组列表里的开关行 */
  layout?: 'inline' | 'row';
}

export function AutoNotifySwitch({
  board,
  isDisconnected,
  layout = 'inline',
}: AutoNotifySwitchProps): React.JSX.Element | null {
  const stored = autoNotifyEnabled(board);
  const remote = board?.access?.remote === true;

  // 动作成功后先用刚才提交的值，直到看板下一轮回包到了为止
  const [override, setOverride] = useState<boolean | null>(null);
  useEffect(() => {
    setOverride(null);
  }, [stored]);

  const action = useAction(autoNotifyAction, {
    isOffline: isDisconnected,
    device: { remote },
    onSuccess: (_data, params) => {
      setOverride(params.enabled);
    },
  });

  if (stored === null) return null;

  const enabled = override ?? stored;
  const blocked = action.disabled || action.isLoading;

  const onChange = (e: React.ChangeEvent<HTMLInputElement>): void => {
    void action.run({ enabled: e.currentTarget.checked });
  };
  const notes = (
    <>
      {action.disabled && action.disabledReason && (
        <p className="leads-auto__hint" role="status" data-auto-notify-hint="1">
          <Text>{action.disabledReason}</Text>
        </p>
      )}
      {action.errorMessage && (
        <p className="leads-auto__hint leads-auto__hint--error" role="alert">
          <Text>{action.errorMessage}</Text>
        </p>
      )}
    </>
  );

  if (layout === 'row') {
    return (
      <div className="auto-notify-row" data-auto-notify-block="1">
        <label className="switch-row">
          <span>
            <Text>异常自动转交领队</Text>
          </span>
          <input
            type="checkbox"
            role="switch"
            className="switch"
            data-auto-notify="1"
            checked={enabled}
            disabled={blocked}
            onChange={onChange}
          />
        </label>
        {notes}
      </div>
    );
  }

  return (
    <div className="leads-auto" data-auto-notify-block="1">
      <label className="leads-auto__label">
        <input
          type="checkbox"
          role="switch"
          data-auto-notify="1"
          checked={enabled}
          disabled={blocked}
          onChange={onChange}
        />
        <Text>异常自动转交领队</Text>
        {!enabled && <span className="leads-auto__off"> · 已关</span>}
      </label>
      {notes}
    </div>
  );
}

export default AutoNotifySwitch;
