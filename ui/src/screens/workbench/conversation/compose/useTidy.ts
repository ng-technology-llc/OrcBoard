/**
 * 润色的流程：向后台要一份整理稿，期间输入框只读；超过 3 秒提示还在整理，超过 20 秒当作失败；
 * 随时可取消，迟到的整理稿不覆盖。整理稿里的图片标记不归模型管：整理前拿出来，整理后原样接在稿子后面。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { postJSON } from '../../../../api/client';
import { joinImageMarks, splitImageMarks } from '../quote/format';
import { IDLE, TIDY_SLOW_MS, TIDY_TIMEOUT_MS, TIMEOUT_REASON, missingKeywords } from './tidy';
import type { TidyState } from './tidy';

export type TidyOutcome =
  | { kind: 'text'; text: string }
  /** 整理稿和原话一样：没什么可看的，原话照发 */
  | { kind: 'same' }
  | { kind: 'kept' }
  | { kind: 'failed' }
  | { kind: 'cancelled' };

export interface TidyControl {
  state: TidyState;
  run: (original: string) => Promise<TidyOutcome>;
  cancel: () => string | null;
  undo: () => string | null;
  reset: () => void;
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null;
}

function reasonOf(err: unknown): string {
  const raw = err instanceof Error ? err.message : '';
  if (/超时/.test(raw)) return TIMEOUT_REASON;
  return raw.replace(/^整理失败[：:]\s*/, '') || '请求失败';
}

export function useTidy(pane: string): TidyControl {
  const [state, setState] = useState<TidyState>(IDLE);
  const token = useRef(0);
  const stateRef = useRef<TidyState>(IDLE);
  const timers = useRef<{ slow: number | null; fail: number | null; abort: AbortController | null }>({
    slow: null,
    fail: null,
    abort: null,
  });

  const put = useCallback((next: TidyState) => {
    stateRef.current = next;
    setState(next);
  }, []);

  // 「已整理」当场提交，连同副作用（光标回框尾、撤掉窗口上接 Esc 的监听）一起做完，再把整理稿交给调用方写进框（#2131）：
  // 分拍落地时，整理稿已在框里而页面还停在「正在整理」，这时的 Esc 被窗口监听吞掉；
  // 框已能打字而副作用晚一拍才跑，用户刚做的全选会被「光标放回框尾」冲掉，新字接在整理稿后面
  const land = useCallback(
    (next: TidyState) => {
      flushSync(() => put(next));
    },
    [put],
  );

  const clearTimers = useCallback(() => {
    const t = timers.current;
    if (t.slow !== null) clearTimeout(t.slow);
    if (t.fail !== null) clearTimeout(t.fail);
    t.slow = null;
    t.fail = null;
    t.abort?.abort();
    t.abort = null;
  }, []);

  useEffect(
    () => () => {
      token.current += 1;
      clearTimers();
    },
    [clearTimers],
  );

  const run = useCallback(
    (original: string): Promise<TidyOutcome> => {
      token.current += 1;
      const mine = token.current;
      let finished = false;
      const current = () => token.current === mine && !finished;
      clearTimers();
      put({ phase: 'pending', original, text: '', settled: null, slow: false, error: '' });
      const { words, marks } = splitImageMarks(original.trim());
      const abort = new AbortController();
      timers.current.abort = abort;

      return new Promise<TidyOutcome>((resolve) => {
        const fail = (reason: string) => {
          if (!current()) return;
          finished = true;
          clearTimers();
          put({ phase: 'error', original, text: '', settled: original, slow: false, error: reason });
          resolve({ kind: 'failed' });
        };
        timers.current.slow = window.setTimeout(() => {
          if (current()) put({ ...stateRef.current, slow: true });
        }, TIDY_SLOW_MS);
        timers.current.fail = window.setTimeout(() => {
          fail(TIMEOUT_REASON);
          abort.abort();
        }, TIDY_TIMEOUT_MS);

        postJSON<unknown>(
          '/api/compose/tidy',
          { pane, items: [words] },
          { timeoutMs: TIDY_TIMEOUT_MS + 5000, signal: abort.signal },
        ).then(
          (data) => {
            if (!current()) return;
            clearTimers();
            if (isRecord(data) && data.kept_original === true) {
              finished = true;
              put({ phase: 'kept', original, text: '', settled: original, slow: false, error: '' });
              resolve({ kind: 'kept' });
              return;
            }
            const raw = isRecord(data) && typeof data.text === 'string' ? splitImageMarks(data.text.trim()).words.trim() : '';
            if (!raw) {
              fail('整理结果为空');
              return;
            }
            const lost = missingKeywords(words, raw);
            if (lost.length > 0) {
              fail(`整理结果丢了「${lost[0]}」`);
              return;
            }
            if (raw === words) {
              finished = true;
              land({ phase: 'done', original, text: raw, settled: original, slow: false, error: '' });
              resolve({ kind: 'same' });
              return;
            }
            const text = joinImageMarks(raw, marks);
            finished = true;
            land({ phase: 'done', original, text, settled: text, slow: false, error: '' });
            resolve({ kind: 'text', text });
          },
          (err: unknown) => {
            if (!current()) return;
            fail(reasonOf(err));
          },
        );
      });
    },
    [pane, clearTimers, put, land],
  );

  const cancel = useCallback((): string | null => {
    const s = stateRef.current;
    if (s.phase !== 'pending') return null;
    token.current += 1;
    clearTimers();
    put(IDLE);
    return s.original;
  }, [clearTimers, put]);

  const undo = useCallback((): string | null => {
    const s = stateRef.current;
    if (s.phase !== 'done') return null;
    put({ phase: 'undone', original: s.original, text: '', settled: s.original, slow: false, error: '' });
    return s.original;
  }, [put]);

  const reset = useCallback(() => {
    token.current += 1;
    clearTimers();
    put(IDLE);
  }, [clearTimers, put]);

  return { state, run, cancel, undo, reset };
}
