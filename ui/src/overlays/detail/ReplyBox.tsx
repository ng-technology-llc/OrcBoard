/**
 * 侧栏底部的回复框：一个输入框、按钮写「发给 <工人名>」。
 *
 * 发送走 actions/reply.ts。回车发送、Shift+回车换行、组字中的回车不发（ComposeBox 负责）。
 * 发送失败：草稿放回输入框，失败原因就地写在输入框下面，按钮恢复可用。
 * 看板断线：发送按钮与输入框停用，草稿保留；若强行调用发送，草稿不丢并就地说明未送达。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useRef, useState, type ReactElement } from 'react';
import { replyAction } from '../../actions/reply';
import { useAction } from '../../actions/useAction';
import { ComposeBox, type ComposeBoxHandle } from '../../parts/compose';
import { Text } from '../../parts/Text';
import { formatErrorMessage } from '../../ui/feedback/messages';

/** 把整块滚进可视区（没有 scrollIntoView 的环境，如 jsdom，不滚） */
function keepBlockInView(el: HTMLElement): void {
  if (typeof el.scrollIntoView === 'function') el.scrollIntoView({ block: 'nearest' });
}

export interface ReplyBoxProps {
  /** 目标窗格 */
  pane: string;
  /** 目标工人名，按钮写「发给 <名字>」 */
  name: string;
  /** 看板断线：发送按钮与输入框停用，草稿保留 */
  offline?: boolean;
  /** 暂时不可发送的原因（如远程机器连不上）：有值时输入框与按钮禁用，框下写这句 */
  unavailable?: string;
}

export function ReplyBox({ pane, name, offline = false, unavailable }: ReplyBoxProps): ReactElement {
  const handleRef = useRef<ComposeBoxHandle | null>(null);
  const pendingRef = useRef<string>('');
  const [failure, setFailure] = useState<string | null>(null);
  const blockRef = useRef<HTMLDivElement | null>(null);
  const unavailableReason = unavailable?.trim() ? unavailable : null;
  const inputDisabled = offline || unavailableReason !== null;

  // 屏幕键盘弹起（视口变矮）时，焦点在回复框里就把整块（框和「发给 …」）滚进可视区；焦点进来时也一样
  useEffect(() => {
    const keepInView = () => {
      const el = blockRef.current;
      if (el && el.contains(document.activeElement)) keepBlockInView(el);
    };
    window.addEventListener('resize', keepInView);
    window.visualViewport?.addEventListener('resize', keepInView);
    return () => {
      window.removeEventListener('resize', keepInView);
      window.visualViewport?.removeEventListener('resize', keepInView);
    };
  }, []);

  // 不套 450 毫秒的点击冷却：冷却会吞掉紧接着的一句话（输入框已经清空，文字就丢了）。
  // 重复发送由 ComposeBox 挡：提交时就清空输入框，第二次回车读到的是空的。
  const act = useAction(replyAction, {
    isOffline: offline,
    cooldownMs: 0,
    onSuccess: () => setFailure(null),
    onError: (err) => {
      // 发送没成功：草稿放回去，等用户再点发送
      if (handleRef.current && handleRef.current.getValue() === '') {
        handleRef.current.setValue(pendingRef.current);
      }
      setFailure(formatErrorMessage(err));
    },
  });

  const send = async (text: string): Promise<void> => {
    pendingRef.current = text;
    if (unavailableReason !== null) {
      if (handleRef.current && handleRef.current.getValue() === '') {
        handleRef.current.setValue(text);
      }
      return;
    }
    if (offline) {
      if (handleRef.current && handleRef.current.getValue() === '') {
        handleRef.current.setValue(text);
      }
      setFailure('无法连接看板服务，暂不能发送');
      return;
    }
    setFailure(null);
    const result = await act.run({ pane, text });
    if (result === undefined && (offline || act.disabled)) {
      if (handleRef.current && handleRef.current.getValue() === '') {
        handleRef.current.setValue(text);
      }
      setFailure('无法连接看板服务，暂不能发送');
    }
  };

  return (
    <div
      ref={blockRef}
      className="detail-reply"
      data-testid="detail-reply"
      onFocus={(e) => keepBlockInView(e.currentTarget)}
    >
      <ComposeBox
        ref={handleRef}
        id={`detail-reply-${pane.replace(/[^A-Za-z0-9_-]/g, '_')}`}
        pane={`detail:${pane}`}
        onSend={send}
        disabled={inputDisabled}
        sendButtonText={`发给 ${name}`}
        ariaLabel={`发给 ${name}`}
        placeholder={`发给 ${name}…`}
        className="detail-reply__box"
      />
      {unavailableReason ? (
        <p className="detail-status__step detail-reply__unavailable">
          <Text>{unavailableReason}</Text>
        </p>
      ) : null}
      {failure ? (
        <p className="detail-reply__error" role="alert">▲ 未送达 · {failure} · 草稿还在输入框里</p>
      ) : null}
    </div>
  );
}
