/**
 * 侧栏里的事项动作：标记完成、删除（先确认）、撤销。
 *
 * 没有单键快捷键。成功后结果原位变化（「✓ 已标记完成 · 撤销」），不弹全局提示条；
 * 失败写在这一块里。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useState, type ReactElement } from 'react';
import { taskAction } from '../../actions/task';
import { useAction } from '../../actions/useAction';
import { InlineConfirm } from '../../ui/feedback/InlineConfirm';
import { formatErrorMessage } from '../../ui/feedback/messages';

export interface TaskActionsProps {
  /** 工作区（项目）标识 */
  ws: string;
  /** 事项编号 */
  id: string;
  /** 事项标题，用于删除前的确认文字 */
  title: string;
  /** 看板断线时停用全部动作 */
  offline?: boolean;
}

type Phase = 'idle' | 'done' | 'deleted';

export function TaskActions({ ws, id, title, offline = false }: TaskActionsProps): ReactElement {
  const [phase, setPhase] = useState<Phase>('idle');
  const [failure, setFailure] = useState<string | null>(null);
  const act = useAction(taskAction, {
    isOffline: offline,
    onError: (err) => setFailure(formatErrorMessage(err)),
  });

  // useAction 自己接住错误（写进 onError），这里只看结果是否成功
  const run = async (action: 'done' | 'delete' | 'undo'): Promise<void> => {
    setFailure(null);
    const result = await act.run({ ws, id, action });
    if (result === undefined) return;
    if (action === 'done') setPhase('done');
    if (action === 'undo') setPhase('idle');
    if (action === 'delete') setPhase('deleted');
  };

  if (phase === 'deleted') {
    return <p className="detail-actions__result" role="status">已删除</p>;
  }

  if (phase === 'done') {
    return (
      <div className="detail-actions" data-testid="detail-actions">
        <p className="detail-actions__result" role="status">✓ 已标记完成</p>
        <button
          type="button"
          className="btn detail-actions__btn"
          data-act="undo"
          disabled={act.disabled || act.isLoading}
          onClick={() => void run('undo')}
        >
          撤销
        </button>
        {failure ? <p className="detail-actions__error" role="alert">▲ {failure}</p> : null}
      </div>
    );
  }

  return (
    <div className="detail-actions" data-testid="detail-actions">
      <button
        type="button"
        className="btn detail-actions__btn"
        data-act="done"
        disabled={act.disabled || act.isLoading}
        onClick={() => void run('done')}
      >
        标记完成
      </button>
      <InlineConfirm
        message={`确认删除「${title}」？`}
        confirmText="确认"
        cancelText="取消"
        disabled={act.disabled || act.isLoading}
        disabledReason={act.disabledReason ?? undefined}
        onConfirm={() => void run('delete')}
      >
        <button
          type="button"
          className="btn danger detail-actions__btn"
          data-act="delete"
          disabled={act.disabled || act.isLoading}
        >
          删除
        </button>
      </InlineConfirm>
      {failure ? <p className="detail-actions__error" role="alert">▲ {failure}</p> : null}
    </div>
  );
}
