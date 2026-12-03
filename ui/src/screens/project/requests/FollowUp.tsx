/**
 * 「跟进」输入框：替 Owner 给这件事的领队发一句话。
 * 输入用可打字框部件 ComposeBox；发送、倒计时与撤销由 Block 决定，这里只管显示和收集输入。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { ComposeBox, type ComposeBoxHandle } from '../../../parts/compose';

export interface FollowUpProps {
  rowId: string;
  /** 发送框的无障碍名称里带上这件事的标题 */
  title: string;
  /** 领队工作中：提示发出后会排队，不打断领队 */
  leadWorking: boolean;
  /** 断线：发送停用，旁边写原因 */
  offline: boolean;
  /** 把话交给 Block 排队（5 秒后真正发出） */
  onQueue: (text: string) => void;
  /** 要还原到框里的话（撤销或失败时由 Block 给出，recoverKey 变了才写回） */
  recoverText: string;
  recoverKey: number;
  /** 发送失败的原因，写在框下面 */
  error?: string;
  /** Esc：关框并回到打开它的入口 */
  onClose: () => void;
  children?: ReactNode;
}

export function FollowUp(props: FollowUpProps): React.JSX.Element {
  const ref = useRef<ComposeBoxHandle | null>(null);
  const [empty, setEmpty] = useState<boolean>(true);
  const { recoverText, recoverKey } = props;

  // 撤销或失败后把话还原到框里（只在 recoverKey 变化时写回，不抢正在输入的字）
  useEffect(() => {
    if (recoverKey === 0) return;
    ref.current?.setValue(recoverText);
    setEmpty(recoverText.trim() === '');
  }, [recoverKey, recoverText]);

  const queue = (text: string): void => {
    const body = text.trim();
    if (!body || props.offline) return;
    ref.current?.clear();
    setEmpty(true);
    props.onQueue(body);
  };

  const sendNow = (): void => {
    const value = ref.current?.getValue() ?? '';
    queue(value);
  };

  const blocked = props.offline || empty;
  const reason = props.offline ? '无法连接看板服务，暂不能发送' : '';

  return (
    <div
      className="owner-req-fu"
      data-owner-fu={props.rowId}
      onKeyDown={(e) => {
        if (e.key === 'Escape') {
          e.preventDefault();
          props.onClose();
        }
      }}
      onInput={() => setEmpty((ref.current?.getValue() ?? '').trim() === '')}
    >
      <p className="owner-req-fu-k meta">{`发给领队（关于「${props.title}」）`}</p>
      <div className="owner-req-fu-field">
        <ComposeBox
          ref={ref}
          id={`owner-fu-${props.rowId}`}
          className="owner-req-fu-text"
          ariaLabel={`跟进：${props.title}`}
          placeholder="补充一句，或催一下进度"
          multiline
          rows={2}
          disabled={props.offline}
          showSendButton={false}
          onSend={queue}
          onValueChange={(v) => setEmpty(v.trim() === '')}
        />
        <button
          type="button"
          className="owner-req-fu-send"
          data-owner-fu-send={props.rowId}
          disabled={blocked}
          onClick={sendNow}
        >
          发送
        </button>
      </div>
      {props.leadWorking ? <p className="owner-req-fu-hint meta">发出后会排队，不会打断领队</p> : null}
      {props.error ? <p className="owner-req-fu-err meta" role="alert">{props.error}</p> : null}
      {reason ? (
        <div className="owner-req-fu-actions">
          <span className="offline-note">{reason}</span>
        </div>
      ) : null}
      {props.children}
    </div>
  );
}

export default FollowUp;
