import React from 'react';
import { InlineConfirm } from '../../../ui/feedback/InlineConfirm';
import { Feedback } from '../../../ui/feedback/Feedback';
import { Text } from '../../../parts/Text';
import type { Row } from '../../../api/types';
import { OFFLINE_REASON, type InPlaceFeedback } from './types';
import { detailTask, openDetail } from '../detailLink';
import styles from './actions.module.css';

export interface TaskActionRowProps {
  task: Row;
  /** 这一行就是当前打开详情的那一行（地址里的 detail=task:<编号> 对上了）：维持选中底色（B-shell-227） */
  selected?: boolean;
  feedback?: InPlaceFeedback;
  errorInfo?: { error: Error; retry: () => void };
  disabled: boolean;
  cooldownMs: number;
  onAction: (taskId: string, actionName: 'done' | 'delete') => Promise<void>;
  onUndo: (taskId: string) => Promise<void>;
}

export function TaskActionRow({
  task,
  selected = false,
  feedback,
  errorInfo,
  disabled,
  cooldownMs,
  onAction,
  onUndo,
}: TaskActionRowProps): React.JSX.Element {
  if (feedback) {
    return (
      <li
        className={`task-feedback ${styles.feedbackRow}`}
        data-task-feedback-id={task.id}
      >
        <Text className={`feedback-msg ${styles.feedbackMsg}`}>
          {feedback.message}
        </Text>
        <button
          type="button"
          className={`btn-undo ${styles.btnUndo}`}
          data-act="undo"
          data-task-id={task.id}
          disabled={disabled}
          onClick={() => onUndo(task.id)}
        >
          撤销
        </button>
      </li>
    );
  }

  return (
    <li
      className={`task project-task-row ${styles.row}${selected ? ` ${styles.rowSelected}` : ''}`}
      data-key={task.id}
      data-task-id={task.id}
      aria-selected={selected}
      tabIndex={0}
      onClick={(e) => {
        // 点行里的按钮（标记完成、删除、确认）不算点行
        if (e.target instanceof Element && e.target.closest('button, a, input')) return;
        openDetail(detailTask(task.id));
      }}
      onKeyDown={(e) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          openDetail(detailTask(task.id));
        }
      }}
    >
      <div className={styles.itemContent}>
        <Text className={`tl-t ${styles.itemTitle}`}>{task.title}</Text>
      </div>

      <div className={`task-actions ${styles.actionsGroup}`}>
        <button
          type="button"
          className={`btn ${styles.btn}`}
          data-act="done"
          data-task-id={task.id}
          disabled={disabled}
          onClick={() => onAction(task.id, 'done')}
        >
          标记完成
        </button>
        <InlineConfirm
          message={`确认删除「${task.title}」？`}
          confirmText="确认"
          cancelText="取消"
          cooldownMs={cooldownMs}
          disabled={disabled}
          disabledReason={OFFLINE_REASON}
          onConfirm={() => onAction(task.id, 'delete')}
        >
          <button
            type="button"
            className={`btn danger ${styles.btn} ${styles.btnDanger}`}
            data-act="delete"
            data-task-id={task.id}
            disabled={disabled}
          >
            删除
          </button>
        </InlineConfirm>
      </div>

      {errorInfo && (
        <div className={styles.errorWrapper}>
          <Feedback error={errorInfo.error} onRetry={errorInfo.retry} />
        </div>
      )}
    </li>
  );
}
