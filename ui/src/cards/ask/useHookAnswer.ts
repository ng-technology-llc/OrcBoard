/**
 * 钩子题的发送（#1383）：交出答案，或不答（聊聊这个、不回答让领队定）。
 * 点击是否接受、怎样暂存与发出，由 AskCard 给（accept、begin，同撤回窗口）；这里只拼请求。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback } from 'react';
import { makeRecord, postAnswerHook, postDeclineHook } from './ask-send';
import type { SendRecord } from './ask-send';
import type { HookQuestion } from './ask-model';

export interface HookAnswer {
  /** 钩子题的全部题目；卡身按它画 */
  questions: HookQuestion[] | null;
  /** 交出答案：键是题目原文，只带答了的题 */
  submit: (answers: Record<string, string>) => void;
  /** 不答：chat 聊聊这个，skip 不回答让领队定 */
  decline: (decline: 'chat' | 'skip') => void;
}

export interface HookAnswerOptions {
  questions: HookQuestion[] | null;
  /** 卡的稳定编号，条目编号由它派生 */
  key: string;
  pane: string;
  askId: string;
  accept: (kind: 'pick' | 'dismiss') => boolean;
  begin: (rec: SendRecord, run: () => Promise<unknown>) => void;
}

export function useHookAnswer(opts: HookAnswerOptions): HookAnswer {
  const { questions, key, pane, askId, accept, begin } = opts;
  const send = useCallback(
    (kind: 'pick' | 'dismiss', label: string, run: (itemId: string) => Promise<unknown>) => {
      if (!accept(kind)) return;
      const rec = makeRecord('dialog', key, { label }, Date.now());
      begin(rec, () => run(rec.itemId));
    },
    [accept, begin, key],
  );
  const submit = useCallback(
    (answers: Record<string, string>) =>
      send('pick', Object.values(answers).join('；'), (item_id) => postAnswerHook({ pane, tool_id: askId, answers, item_id })),
    [send, pane, askId],
  );
  const decline = useCallback(
    (kind: 'chat' | 'skip') =>
      send(kind === 'chat' ? 'pick' : 'dismiss', kind === 'chat' ? '聊聊这个' : '跳过（领队定）', (item_id) =>
        postDeclineHook({ pane, tool_id: askId, decline: kind, item_id }),
      ),
    [send, pane, askId],
  );
  return { questions, submit, decline };
}
