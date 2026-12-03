/**
 * 「已完成，待关闭」折开后的「关闭这 N 个窗口」：原位确认，Esc 收起，关完在原位写一行结果。
 *
 * 破坏性操作照全站规矩：原位确认、Esc 收起、结果一行。
 * 关窗走存储清理那一套接口：先读 `/api/resources` 拿到这一轮检查的标识和这些窗格的项，
 * 再用 `/api/resources/clean` 带上 `check_id`/`checked_at`，后台据此核对页面上看到的是不是这一行。
 * 断线、远程访问（关窗只在本机做）时按钮停用并写明原因。
 * 不变式：除 as const 外没有类型断言；后台字符串经 parts/Text。
 */

import { useCallback, useEffect, useRef, useState, type JSX } from 'react';
import { getJSON, postJSON } from '../../../../api/client';
import { Text } from '../../../../parts/Text';
import { useRegisterLayer } from '../../../../ui/Layers';
import { closeOutcomeOf, closePlanOf, closeResultText } from './closePlan';
import './close-windows.css';

export interface CloseWindowsProps {
  /** 只关这些窗格（「已完成，待关闭」这一组的工人） */
  panes: readonly string[];
  /** 看板断线：不能关 */
  offline?: boolean;
  /** 远程访问：关窗只在本机做 */
  remote?: boolean;
}

type Phase = 'idle' | 'confirm' | 'working' | 'done';

const LAYER_ID = 'wk-close-windows';

export function CloseWindows({ panes, offline = false, remote = false }: CloseWindowsProps): JSX.Element | null {
  const [phase, setPhase] = useState<Phase>('idle');
  const [result, setResult] = useState<string>('');
  const [error, setError] = useState<string>('');
  const trigger = useRef<HTMLButtonElement | null>(null);
  const confirmBtn = useRef<HTMLButtonElement | null>(null);
  const restoresFocus = useRef<boolean>(false);

  const blocked = offline || remote;
  const blockReason = offline
    ? '无法连接看板服务，暂不能操作'
    : remote
      ? '请在电脑上操作'
      : '';

  const cancel = useCallback((): void => {
    restoresFocus.current = true;
    setPhase('idle');
  }, []);

  // 确认框是这一层弹层：Esc 只收它，焦点回到「关闭这 N 个窗口」
  useRegisterLayer({ id: LAYER_ID, isOpen: phase === 'confirm', close: cancel });

  // 确认块展开时焦点落在确认按钮上；收起后回到触发它的那个按钮（Safari 点按钮本来就不给它焦点，所以自己放）
  useEffect(() => {
    if (phase === 'confirm') {
      confirmBtn.current?.focus();
      return;
    }
    if (restoresFocus.current) {
      restoresFocus.current = false;
      trigger.current?.focus();
    }
  }, [phase]);

  if (panes.length === 0) return null;

  const closeAll = async (): Promise<void> => {
    setPhase('working');
    setError('');
    try {
      const raw = await getJSON<unknown>('/api/resources');
      const plan = closePlanOf(raw, panes);
      if (plan.targets.length === 0) {
        setResult('这些窗口已不存在');
        setPhase('done');
        return;
      }
      const body: Record<string, unknown> = { ids: plan.targets.map((t) => t.id) };
      if (plan.checkId !== null) body['check_id'] = plan.checkId;
      if (plan.checkedAt !== null) body['checked_at'] = plan.checkedAt;
      const out = await postJSON<unknown>('/api/resources/clean', body);
      setResult(closeResultText(closeOutcomeOf(out, plan.targets.length)));
      setPhase('done');
    } catch (err) {
      setError(err instanceof Error ? `关闭失败：${err.message}` : '关闭失败：后台没有回应');
      setPhase('confirm');
    }
  };

  return (
    <div className="wk-close" data-testid="workers-close">
      {phase === 'confirm' ? (
        <div className="wk-close-box" role="group" aria-label="确认关闭窗口">
          <p className="wk-close-msg">
            <Text>{`关闭这 ${panes.length} 个窗口？窗口里的终端内容会丢失。`}</Text>
          </p>
          <div className="wk-close-btns">
            <button
              type="button"
              className="wk-close-yes"
              ref={confirmBtn}
              onClick={() => void closeAll()}
            >
              确认关闭
            </button>
            <button type="button" className="wk-close-no" onClick={cancel}>
              取消
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          className="wk-close-btn"
          ref={trigger}
          disabled={blocked || phase === 'working'}
          title={blocked ? blockReason : undefined}
          onClick={() => {
            setResult('');
            setError('');
            setPhase('confirm');
          }}
        >
          {`关闭这 ${panes.length} 个窗口`}
        </button>
      )}
      {phase !== 'confirm' && blocked ? (
        <span className="wk-close-reason">
          <Text>{blockReason}</Text>
        </span>
      ) : null}

      {error !== '' ? (
        <p className="wk-close-error" role="alert">
          <Text>{error}</Text>
        </p>
      ) : null}

      {phase === 'done' && result !== '' ? (
        <p className="wk-close-done" role="status">
          <Text>{result}</Text>
        </p>
      ) : null}
    </div>
  );
}

export default CloseWindows;
