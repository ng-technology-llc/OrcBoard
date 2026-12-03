/**
 * 项目页动作模块
 *
 * 工单任务：标记完成、删除（原位确认）、撤销。
 * 结果在原位变化，没有全局提示条；失败写在出错的那一行，可重试。
 * 断线时所有动作控件停用并展示原因。
 * 不变式：没有类型断言（as const 除外）。画面不引用别的画面、不直接引用 Radix。
 */

import React, { useState, useCallback, useRef, useEffect, useMemo, useSyncExternalStore } from 'react';
import { useBoard } from '../../../api/board';
import { taskAction } from '../../../actions/task';
import type { ActionDefinition } from '../../../define/define';
import { isRow } from '../../../api/guards';
import { countUnfinishedItems } from '../../../model/counts';
import type { Row } from '../../../api/types';
import {
  ACTION_COOLDOWN_MS,
  OFFLINE_REASON,
  type ProjectActionsBlockProps,
  type InPlaceFeedback,
} from './types';
import { TaskActionRow } from './TaskActionRow';
import styles from './actions.module.css';

export { ACTION_COOLDOWN_MS, OFFLINE_REASON };
export type { ProjectActionsBlockProps };

type FeedbackMap = Record<string, InPlaceFeedback>;
type ErrorInfo = { error: Error; retry: () => void };
type ErrorMap = Record<string, ErrorInfo>;

/** 地址里的 detail= 参数（`#w1?detail=task:t30` 的 `task:t30`）；没有就返回空串 */
function detailFromHash(hash: string): string {
  const query = hash.split('?')[1] ?? '';
  for (const kv of query.split('&')) {
    if (kv.startsWith('detail=')) return kv.slice('detail='.length);
  }
  return '';
}

/** 跟着地址变：当前打开详情的是哪一项（`task:<编号>` / `worker:<窗格>`） */
function useDetailParam(): string {
  return useSyncExternalStore(
    (listener) => {
      window.addEventListener('hashchange', listener);
      return () => window.removeEventListener('hashchange', listener);
    },
    () => detailFromHash(window.location.hash),
    () => '',
  );
}

/**
 * 每条项目最后点开的那个工单行（`detail=task:<编号>`）。关掉侧栏、去别的画面再回来都还认它，
 * 这样才能维持选中底色（B-shell-227，docs/design/router.md：选中的行随历史一起恢复）。
 * 只记在本模块里：换一个标签页、刷新后从看板重新开始，不写 localStorage。
 */
const lastSelectedTask = new Map<string, string>();

function withEntry<T>(map: Record<string, T>, key: string, value: T | undefined): Record<string, T> {
  const next = { ...map };
  if (value === undefined) {
    delete next[key];
  } else {
    next[key] = value;
  }
  return next;
}

/**
 * 看板轮询换数据时保留已处理的行：被「标记完成」「删除」的行服务端已不再列出，
 * 但原位反馈和撤销还要在，直到撤销或离开页面。保留的行放回它原来的位置。
 */
function keepProcessed<T extends { id: string }>(
  prev: T[],
  next: T[],
  feedbacks: FeedbackMap,
): T[] {
  const nextIds = new Set(next.map((item) => item.id));
  const result = [...next];
  prev.forEach((item, i) => {
    if (nextIds.has(item.id) || !feedbacks[item.id]) return;
    // 锚点：它前面最近的、仍在结果里的行
    const anchor = prev
      .slice(0, i)
      .reverse()
      .find((p) => result.some((r) => r.id === p.id));
    const pos = anchor ? result.findIndex((r) => r.id === anchor.id) + 1 : 0;
    result.splice(pos, 0, item);
  });
  return result;
}

function toError(err: unknown): Error {
  return err instanceof Error ? err : new Error(String(err));
}

async function invoke<TParams, TResult>(
  action: ActionDefinition<TParams, TResult>,
  params: TParams,
): Promise<TResult> {
  if (!action.run) {
    throw new Error('动作未定义执行逻辑');
  }
  return action.run(params);
}

export function ProjectActionsBlock({
  ws,
  disabled = false,
  initialRows,
  cooldownMs = ACTION_COOLDOWN_MS,
  onActionComplete,
}: ProjectActionsBlockProps): React.JSX.Element {
  const [tasks, setTasks] = useState<Row[]>(() => initialRows ?? []);
  // 原位反馈：被「标记完成」「删除」的行显示反馈与撤销
  const [feedbacks, setFeedbacks] = useState<FeedbackMap>({});
  const [errorMap, setErrorMap] = useState<ErrorMap>({});
  const lastClickRef = useRef<number>(0);
  // 当前选中（打开过详情）的那一行：地址写 detail=task:<编号> 时记下来，侧栏关掉后这一行仍维持底色（B-shell-227）
  const detail = useDetailParam();
  const [selectedTaskId, setSelectedTaskId] = useState<string | null>(
    () => lastSelectedTask.get(ws) ?? null,
  );

  useEffect(() => {
    if (!detail.startsWith('task:')) return;
    const id = detail.slice('task:'.length);
    lastSelectedTask.set(ws, id);
    setSelectedTaskId(id);
  }, [detail, ws]);
  // 轮询回调只读最新的反馈表，不因反馈变化重新套用服务端数据
  const feedbacksRef = useRef<FeedbackMap>(feedbacks);

  useEffect(() => {
    feedbacksRef.current = feedbacks;
  }, [feedbacks]);

  useEffect(() => {
    if (initialRows) setTasks((prev) => keepProcessed(prev, initialRows, feedbacksRef.current));
  }, [initialRows]);

  const checkCooldown = useCallback((): boolean => {
    if (cooldownMs <= 0) return true;
    const now = Date.now();
    if (now - lastClickRef.current < cooldownMs) return false;
    lastClickRef.current = now;
    return true;
  }, [cooldownMs]);

  /**
   * 原位执行一次动作：先改字（optimistic），失败时回到 rollback 的状态并给出错误与重试。
   */
  const perform = useCallback(
    async (
      key: string,
      optimistic: InPlaceFeedback | undefined,
      rollback: InPlaceFeedback | undefined,
      actionName: string,
      call: () => Promise<unknown>,
      retry: () => void,
    ): Promise<void> => {
      setFeedbacks((prev) => withEntry(prev, key, optimistic));
      setErrorMap((prev) => withEntry<ErrorInfo>(prev, key, undefined));
      try {
        await call();
        onActionComplete?.(actionName, key);
      } catch (err) {
        setFeedbacks((prev) => withEntry(prev, key, rollback));
        setErrorMap((prev) => withEntry<ErrorInfo>(prev, key, { error: toError(err), retry }));
      }
    },
    [onActionComplete],
  );

  const handleTaskAction = useCallback(
    async (taskId: string, actionName: 'done' | 'delete'): Promise<void> => {
      if (disabled || !checkCooldown()) return;
      const task = tasks.find((t) => t.id === taskId);
      if (!task) return;
      const feedback: InPlaceFeedback = {
        id: taskId,
        kind: 'task',
        action: actionName,
        message: actionName === 'done' ? '已标记完成' : '已删除',
        item: task,
      };
      await perform(
        taskId,
        feedback,
        undefined,
        actionName,
        () => invoke(taskAction, { ws, id: taskId, action: actionName }),
        () => void handleTaskAction(taskId, actionName),
      );
    },
    [checkCooldown, disabled, perform, tasks, ws],
  );

  const handleUndoTask = useCallback(
    async (taskId: string): Promise<void> => {
      if (disabled || !checkCooldown()) return;
      const feedback = feedbacks[taskId];
      if (!feedback) return;
      await perform(
        taskId,
        undefined,
        feedback,
        'undo',
        () => invoke(taskAction, { ws, id: taskId, action: 'undo' }),
        () => void handleUndoTask(taskId),
      );
    },
    [checkCooldown, disabled, feedbacks, perform],
  );

  // 「N 项」经 model/counts.ts 取数；挂着原位反馈的行不计入
  const taskFeedbackIds = useMemo(
    () => new Set(Object.keys(feedbacks)),
    [feedbacks],
  );
  const taskCount = countUnfinishedItems(tasks, taskFeedbackIds);

  return (
    <div className={styles.root} role="region" aria-label="项目动作控制">
      {disabled && (
        <span className={`actions-disabled-reason ${styles.disabledReason}`}>{OFFLINE_REASON}</span>
      )}

      {tasks.length > 0 && (
        <section className={`stage project-tasks ${styles.section}`} data-stage="project-tasks">
          <div className={styles.sectionHeader}>
            <h3 className={`heading ${styles.heading}`}>任务清单</h3>
            <span className={`task-count ${styles.count}`}>{taskCount} 项</span>
          </div>
          <ul className={`task-list ${styles.list}`}>
            {tasks.map((task) => (
              <TaskActionRow
                key={task.id}
                task={task}
                selected={selectedTaskId !== null && task.id === selectedTaskId}
                feedback={feedbacks[task.id]}
                errorInfo={errorMap[task.id]}
                disabled={disabled}
                cooldownMs={cooldownMs}
                onAction={handleTaskAction}
                onUndo={handleUndoTask}
              />
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

export default function Block(props: { ws: string; disabled?: boolean }): React.JSX.Element {
  const { data, isDisconnected } = useBoard();
  const currentProject = useMemo(
    () => data?.board?.projects?.find((p) => p.id === props.ws),
    [data, props.ws],
  );
  const rows = useMemo(() => {
    if (!currentProject?.rows) return undefined;
    return currentProject.rows.filter(isRow);
  }, [currentProject]);

  return (
    <ProjectActionsBlock
      ws={props.ws}
      disabled={props.disabled ?? isDisconnected}
      initialRows={rows}
    />
  );
}
