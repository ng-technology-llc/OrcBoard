/**
 * 答题卡的「自行填写」：胶囊输入框，左边「＋」菜单（添加图片、润色开关），右边圆形发送（#1637）
 *
 * • 开关开启时点发送，先请后台整理，整理稿放回框里，再点一次发送才发出；
 *   整理期间发送按钮写「取消整理」；Esc 回到原话；整理失败保留原话。
 * • 带图片时只把文字交给整理，图片标记单独一行接在整理稿下方。
 * • 手机宽度下回车是换行，不直接发出。
 * 不变式：没有类型断言（as const 除外）。
 */

import {
  forwardRef,
  useCallback,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from 'react';
import type { ChangeEvent, ClipboardEvent, KeyboardEvent, ReactElement } from 'react';
import { ComposeBox, useKeepInView } from '../../parts/compose';
import type { ComposeBoxHandle } from '../../parts/compose';
import { getTidyPref, setTidyPref } from '../../api/prefs';
import { MenuButton, MenuCheckboxItem, MenuItem } from '../../ui/MenuButton';
import { postPasteImage, postTidy, readImagePath, readTidyText } from './ask-send';
import { PlusIcon } from './ask-icons';

export interface WriteInHandle {
  getValue: () => string;
  focus: () => void;
}

export interface WriteInProps {
  pane: string;
  /** 输入框的 DOM 编号，同一页面里要唯一 */
  id: string;
  disabled?: boolean;
  /** 挂载时是否自动聚焦（只在用户点「自行填写」展开时传 true） */
  autoFocus?: boolean;
  /** 撤回或失败后放回框里的字；换一个对象即再放回一次 */
  restore?: { text: string } | null;
  placeholder?: string;
  /** 点发送或回车：交出最终要发的字 */
  onSubmit: (text: string) => void;
  /** 每次输入后交出框里现在的字（没发出去的草稿按卡存下来） */
  onDraftChange?: (text: string) => void;
}

type Phase = 'idle' | 'tidying' | 'draft';

/** 整理稿至少显示这么久再放回框里，避免一闪而过 */
const MIN_TIDY_MS = 800;
/** 整理超过这个时长算失败 */
const TIDY_TIMEOUT_MS = 30000;

const IMAGE_MARK = /^\[图片[^\]]*\]$/;
const IMAGE_DATA = /data:image\/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=]*/g;

function splitMarks(text: string): { body: string; marks: string[] } {
  const marks: string[] = [];
  const body: string[] = [];
  for (const line of text.split('\n')) {
    if (IMAGE_MARK.test(line.trim())) marks.push(line.trim());
    else body.push(line);
  }
  return { body: body.join('\n').trim(), marks };
}

function joinMarks(body: string, marks: string[]): string {
  return marks.length > 0 ? `${body}\n${marks.join('\n')}` : body;
}

function isPhoneInput(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia('(max-width: 480px)').matches || window.matchMedia('(pointer: coarse)').matches;
}

const tidyListeners = new Set<(on: boolean) => void>();

function changeTidy(on: boolean): void {
  setTidyPref(on);
  for (const fn of tidyListeners) fn(on);
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = reader.result;
      if (typeof result !== 'string') {
        reject(new Error('读取图片失败'));
        return;
      }
      resolve(result.slice(result.indexOf(',') + 1));
    };
    reader.onerror = () => reject(new Error('读取图片失败'));
    reader.readAsDataURL(file);
  });
}

/** 草稿按「这张卡」存：同一个领队的发话框也用 pane 存草稿，混用会互相盖掉 */
const DRAFT_PREFIX = 'ask-answer:';

export const WriteIn = forwardRef<WriteInHandle, WriteInProps>(function WriteIn(props, ref): ReactElement {
  const { pane, id, disabled = false, autoFocus = false, restore, placeholder, onSubmit, onDraftChange } = props;
  // 草稿键跟着输入框编号走：题卡在原地重画、切到别的画面再回来，框里打的字都还在
  const draftKey = `${DRAFT_PREFIX}${id}`;
  const boxRef = useRef<ComposeBoxHandle>(null);
  const [tidyOn, setTidyOn] = useState<boolean>(() => getTidyPref());
  const [phase, setPhase] = useState<Phase>('idle');
  const [note, setNote] = useState<string | null>(null);

  const originalRef = useRef('');
  const skipRef = useRef(false);
  const tokenRef = useRef(0);
  const startedRef = useRef(0);
  const marksRef = useRef<string[]>([]);
  const timersRef = useRef<ReturnType<typeof setTimeout>[]>([]);

  useImperativeHandle(
    ref,
    () => ({
      getValue: () => boxRef.current?.getValue() ?? '',
      focus: () => boxRef.current?.focus(),
    }),
    [],
  );

  // 开关在页面上所有答题卡之间同步，刷新后保持
  useEffect(() => {
    const onChange = (on: boolean): void => setTidyOn(on);
    tidyListeners.add(onChange);
    const onStorage = (): void => setTidyOn(getTidyPref());
    window.addEventListener('storage', onStorage);
    return () => {
      tidyListeners.delete(onChange);
      window.removeEventListener('storage', onStorage);
      for (const t of timersRef.current) clearTimeout(t);
    };
  }, []);

  // 矮屏键盘弹起、窗口变矮时光标在框里就把框带回视野（和发送框同一套做法，#1288）
  useKeepInView(() => boxRef.current?.getElement() ?? null, []);

  useEffect(() => {
    if (restore) boxRef.current?.setValue(restore.text);
  }, [restore]);

  // 整理期间输入框只读
  useEffect(() => {
    const el = boxRef.current?.getElement();
    if (el) el.readOnly = phase === 'tidying';
  }, [phase]);

  const keep = useCallback((value: string) => {
    // 可打字框发送后会清空，这里在同一轮事件结束后放回
    queueMicrotask(() => boxRef.current?.setValue(value));
  }, []);

  const settle = useCallback(
    (draft: string, token: number) => {
      const wait = Math.max(0, MIN_TIDY_MS - (Date.now() - startedRef.current));
      const timer = setTimeout(() => {
        if (tokenRef.current !== token) return;
        // 放回整理稿后这一轮即告结束：迟到的失败或第二份整理稿都不再生效
        tokenRef.current += 1;
        boxRef.current?.setValue(joinMarks(draft, marksRef.current));
        setPhase('draft');
      }, wait);
      timersRef.current.push(timer);
    },
    [],
  );

  const fail = useCallback((token: number) => {
    if (tokenRef.current !== token) return;
    tokenRef.current += 1;
    skipRef.current = true;
    boxRef.current?.setValue(originalRef.current);
    setPhase('idle');
    setNote('整理失败，已保留原话');
  }, []);

  const startTidy = useCallback(
    (text: string) => {
      const { body, marks } = splitMarks(text);
      const clean = body.replace(IMAGE_DATA, '').trim();
      originalRef.current = text;
      marksRef.current = marks;
      startedRef.current = Date.now();
      tokenRef.current += 1;
      const token = tokenRef.current;
      setPhase('tidying');
      setNote(null);
      keep(text);
      postTidy({ pane, items: [clean] }).then(
        (res) => {
          if (tokenRef.current !== token) return;
          const draft = readTidyText(res);
          if (draft) settle(draft, token);
          else fail(token);
        },
        () => fail(token),
      );
      timersRef.current.push(setTimeout(() => fail(token), TIDY_TIMEOUT_MS));
    },
    [fail, keep, pane, settle],
  );

  const handleSend = useCallback(
    (text: string) => {
      if (phase === 'tidying') {
        tokenRef.current += 1;
        setPhase('idle');
        keep(originalRef.current);
        return;
      }
      const direct = phase === 'draft' || skipRef.current || !tidyOn || !splitMarks(text).body;
      if (direct) {
        skipRef.current = false;
        setPhase('idle');
        setNote(null);
        onSubmit(text);
        return;
      }
      startTidy(text);
    },
    [keep, onSubmit, phase, startTidy, tidyOn],
  );

  const handleKeyDownCapture = useCallback((e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey && isPhoneInput()) {
      // 手机键盘上回车是换行；发送只走按钮
      e.stopPropagation();
    }
  }, []);

  const handleKeyDown = useCallback(
    (e: KeyboardEvent<HTMLDivElement>) => {
      if (e.key === 'Escape' && phase === 'draft') {
        e.stopPropagation();
        boxRef.current?.setValue(originalRef.current);
        skipRef.current = true;
        setPhase('idle');
        setNote('已回到原话');
      }
    },
    [phase],
  );

  // 贴进来的和「＋」里选的图片走同一条路：传给后台，框里接一行图片标记
  const addImages = useCallback((files: File[]) => {
    for (const file of files) {
      fileToBase64(file)
        .then((data) => postPasteImage({ data }))
        .then((res) => {
          const path = readImagePath(res);
          const mark = path ? `[图片：${path}]` : '[图片]';
          const cur = boxRef.current?.getValue() ?? '';
          boxRef.current?.setValue(cur ? `${cur}\n${mark}` : mark);
          onDraftChange?.(boxRef.current?.getValue() ?? '');
        })
        .catch(() => setNote('图片未能添加'));
    }
  }, [onDraftChange]);

  const handlePaste = useCallback(
    (e: ClipboardEvent<HTMLDivElement>) => {
      const files = Array.from(e.clipboardData.files).filter((f) => f.type.startsWith('image/'));
      if (files.length === 0) return;
      e.preventDefault();
      addImages(files);
    },
    [addImages],
  );

  const fileRef = useRef<HTMLInputElement>(null);
  const handlePicked = useCallback(
    (e: ChangeEvent<HTMLInputElement>) => {
      const files = Array.from(e.currentTarget.files ?? []).filter((f) => f.type.startsWith('image/'));
      e.currentTarget.value = '';
      addImages(files);
    },
    [addImages],
  );

  const setTidy = useCallback((next: boolean) => {
    setTidyOn(next);
    changeTidy(next);
  }, []);

  return (
    <div
      className="ask-write"
      data-phase={phase}
      onKeyDownCapture={handleKeyDownCapture}
      onKeyDown={handleKeyDown}
      onPaste={handlePaste}
      onInput={() => {
        setNote(null);
        onDraftChange?.(boxRef.current?.getValue() ?? '');
      }}
    >
      <div className="ask-write__pill">
        <MenuButton aria-label="添加图片、润色" icon={<PlusIcon />} variant="plain" disabled={disabled} data-testid="ask-write-plus">
          <MenuItem onSelect={() => fileRef.current?.click()}>添加图片</MenuItem>
          <MenuCheckboxItem checked={tidyOn} onCheckedChange={setTidy}>
            润色
          </MenuCheckboxItem>
        </MenuButton>
        <ComposeBox
          ref={boxRef}
          id={id}
          pane={draftKey}
          className="ask-write__box"
          ariaLabel="自行填写"
          placeholder={placeholder ?? '自行填写'}
          autoFocus={autoFocus}
          rows={1}
          disabled={disabled}
          sendButtonText={phase === 'tidying' ? '取消整理' : '发送'}
          onSend={handleSend}
        />
      </div>
      <input ref={fileRef} type="file" accept="image/*" multiple hidden onChange={handlePicked} />
      {tidyOn || note ? (
        <p className="ask-write__tools">
          {tidyOn ? <span className="ask-write__tidy">润色已开</span> : null}
          {note ? <span className="ask-write__note">{note}</span> : null}
        </p>
      ) : null}
    </div>
  );
});

export default WriteIn;
