/**
 * 可打字框部件 (ComposeBox)
 *
 * 规范与要点（依试点二验证之写法）：
 * 1. 输入框不受控：值保存在 DOM 中，轮询数据与父级重画不碰它；发送时读取 DOM 的值再清空。
 * 2. 组字保护：内部记录 compositionstart / compositionend，同时兼容 nativeEvent.isComposing
 *    与 keyCode === 229；三者任一成立，回车不触发提交（保护输入法候选选字）。
 * 3. 回车发送与换行规则：允许多行时（multiline 默认为 true），按 Enter 发送，Shift+Enter 换行；
 *    单行模式下（multiline === false）按 Enter 直接发送。空白内容不发送。
 * 4. 草稿持久化与合并：按窗格标识（pane）通过 api/drafts 隔离存取；页面刷新后自动还原草稿；
 *    外部 appendDraft 在非组字时即时并入，组字中时排队缓冲并在组字结束后合并。
 * 5. 手机键盘贴底：外层容器采用 sticky 贴底排版，配合 safe-area 留白，防止视口压缩时被遮挡。
 * 5b. 随字长高（#1352）：字不到一行半就是原高；多了框跟着长，长到可视高度的三成（compose.css 的 max-height）
 *    为止，再多在框里滚。清空、发出后回原高。每次值变（打字、粘贴、草稿并入、外部 setValue / clear、发出）都重量一次。
 * 6. 不变式：禁止除 as const 以外的任何类型断言；部件不引用任何画面或弹层。
 */

import {
  memo,
  useRef,
  useLayoutEffect,
  useEffect,
  useCallback,
  forwardRef,
  useImperativeHandle,
} from 'react';
import type { KeyboardEvent, FormEvent, Ref, ClipboardEvent } from 'react';
import { useState } from 'react';
import { postJSON } from '../../api/client';
import {
  getDraft,
  setDraft,
  clearDraft,
  subscribeDraft,
} from '../../api/drafts';
import './compose.css';

export interface ComposeBoxProps {
  /** 发送动作回调（入参为已去除首尾空白的提交文本） */
  onSend: (text: string) => void | Promise<void>;
  /** 占位提示文字，默认「输入要发送的消息…」 */
  placeholder?: string;
  /** 是否允许多行（默认 true：Enter 发送，Shift+Enter 换行；false 时直接单行回车发送） */
  multiline?: boolean;
  /** 窗格标识（草稿按窗格隔离存储、页面刷新留存及 appendDraft 并入依赖此键） */
  pane?: string;
  /** 是否禁用 */
  disabled?: boolean;
  /** 容器自定义 CSS 类名 */
  className?: string;
  /** 输入框 DOM ID，默认 'compose-box' */
  id?: string;
  /** 自动聚焦 */
  autoFocus?: boolean;
  /** 是否展示发送按钮，默认 true */
  showSendButton?: boolean;
  /** 发送按钮文案，默认「发送」 */
  sendButtonText?: string;
  /** 无障碍说明标签 */
  ariaLabel?: string;
  /** 输入框行数，多行模式下默认 2，单行模式下为 1 */
  rows?: number;
  /** 回车是否发送（默认 true）。为 false 时回车照常换行，发送只靠外面的按钮（屏幕键盘弹起时用） */
  enterSends?: boolean;
  /** 输入框的值变了（打字、粘贴、外部 setValue / clear / 发送后清空）时通知外面，供外面的按钮判断有没有字 */
  onValueChange?: (value: string) => void;
}

export interface ComposeBoxHandle {
  focus: () => void;
  blur: () => void;
  getValue: () => string;
  setValue: (value: string) => void;
  clear: () => void;
  getElement: () => HTMLTextAreaElement | null;
  /** 和回车一样提交当前的字（外面的「发送」按钮用） */
  submit: () => void;
  /** 传几张图并把图片记号插进光标处（「＋」菜单的「添加图片」用，和粘贴图片同一条路） */
  addImages: (files: readonly File[]) => void;
}

// ---------- 粘贴图片 ----------

export interface UsePasteImagesOptions {
  getBox: () => HTMLTextAreaElement | null;
  /** 新内容放进输入框并把光标放到 caret */
  put: (value: string, caret: number) => void;
  disabled?: boolean;
}

export interface PasteImagesState {
  uploading: boolean;
  error: string;
  onPaste: (e: ClipboardEvent<HTMLElement>) => void;
  /** 把几张图传上去，再把「[图片：路径]」插进输入框的光标处（「＋」菜单的「添加图片」用；和粘贴同一条路） */
  addFiles: (files: readonly File[]) => void;
}

function readBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error ?? new Error('无法读取剪贴板图片'));
    reader.onload = () => {
      const result = typeof reader.result === 'string' ? reader.result : '';
      resolve(result.slice(result.indexOf(',') + 1));
    };
    reader.readAsDataURL(file);
  });
}

async function uploadImage(file: File): Promise<string> {
  const data = await readBase64(file);
  const res = await postJSON<{ path?: unknown }>('/api/paste-image', { data });
  if (typeof res.path !== 'string' || !res.path) throw new Error('服务端没有返回图片路径');
  return res.path;
}

/**
 * 粘贴图片：剪贴板里只有图片、没有文字时，传给后台存成文件，再把「[图片：路径]」插进输入框的光标处；
 * 一次粘多张按顺序传完再一起插入。同时有文字和图片就当普通文字粘贴，不传图。传图失败：输入框里的字不动，就地显示原因。
 * 「添加图片」选的文件走同一条路（addFiles）：光标不在框里时插在框里最后记下的光标处。
 */
export function usePasteImages({ getBox, put, disabled = false }: UsePasteImagesOptions): PasteImagesState {
  const [count, setCount] = useState(0);
  const [error, setError] = useState('');
  const pending = useRef(0);

  const addFilesAt = useCallback(
    (files: readonly File[], saved: number) => {
      if (files.length === 0) return;
      pending.current += 1;
      setCount(pending.current);
      setError('');
      void (async () => {
        const marks: string[] = [];
        let failure = '';
        for (const file of files) {
          try {
            marks.push(`[图片：${await uploadImage(file)}]`);
          } catch (err) {
            failure = err instanceof Error ? err.message : '请求失败';
            break;
          }
        }
        pending.current -= 1;
        setCount(pending.current);
        if (failure) setError(`图片没有传上去：${failure}`);
        const target = getBox();
        if (marks.length > 0 && target) {
          const at = Math.max(0, Math.min(document.activeElement === target ? (target.selectionStart ?? saved) : saved, target.value.length));
          // 和答题卡一样：光标所在行已经有字，标记先换一行，单列一行
          const lineStart = target.value.lastIndexOf('\n', at - 1) + 1;
          const lead = target.value.slice(lineStart, at).trim() !== '' ? '\n' : '';
          const insert = `${lead}${marks.join(' ')}`;
          put(`${target.value.slice(0, at)}${insert}${target.value.slice(at)}`, at + insert.length);
        }
      })();
    },
    [getBox, put],
  );

  const onPaste = useCallback(
    (e: ClipboardEvent<HTMLElement>) => {
      if (disabled) return;
      const data = e.clipboardData;
      const files: File[] = [];
      for (const item of Array.from(data.items)) {
        if (item.kind !== 'file' || !item.type.startsWith('image/')) continue;
        const file = item.getAsFile();
        if (file) files.push(file);
      }
      if (files.length === 0) return;
      const box = getBox();
      if (!box) return;
      const pastedText = data.getData('text/plain');
      const saved = box.selectionStart ?? box.value.length;
      e.preventDefault();
      // 图片这里已经处理了：不再冒泡，外层（比如答题卡的自行填写）不会再传一次、再插一个标记
      e.stopPropagation();
      if (pastedText.trim() !== '') {
        const end = box.selectionEnd ?? saved;
        put(`${box.value.slice(0, saved)}${pastedText}${box.value.slice(end)}`, saved + pastedText.length);
        return;
      }
      addFilesAt(files, saved);
    },
    [disabled, getBox, put, addFilesAt],
  );

  const addFiles = useCallback(
    (files: readonly File[]) => {
      if (disabled) return;
      const box = getBox();
      if (!box) return;
      addFilesAt(files, box.selectionStart ?? box.value.length);
    },
    [disabled, getBox, addFilesAt],
  );

  return { uploading: count > 0, error, onPaste, addFiles };
}

/**
 * 让输入框的高度跟着字走：先放回样式给的原高，字装得下就不动；装不下就长到刚好装下。
 * 三成的上限不在这里，由样式的 max-height 夹（见 compose.css；键盘弹起时手机页另有一条按可视区域算的）。
 * 框里已滚动的位置保留：量的时候高度被放回，浏览器会把它归零。
 */
export function fitHeight(el: HTMLTextAreaElement | null): void {
  if (!el) return;
  const scrollTop = el.scrollTop;
  el.style.height = '';
  if (el.scrollHeight > el.clientHeight) {
    const border = el.offsetHeight - el.clientHeight;
    el.style.height = `${el.scrollHeight + border}px`;
  }
  el.scrollTop = scrollTop;
}

function ComposeBoxImpl(
  props: ComposeBoxProps,
  forwardedRef: Ref<ComposeBoxHandle>,
) {
  const {
    onSend,
    placeholder = '输入要发送的消息…',
    multiline = true,
    pane,
    disabled = false,
    className = '',
    id = 'compose-box',
    autoFocus = false,
    showSendButton = true,
    sendButtonText = '发送',
    ariaLabel = '输入要发送的消息',
    rows,
    enterSends = true,
    onValueChange,
  } = props;

  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const composingRef = useRef(false);
  // 回调放进 ref：父级每次重画换了函数，不让它改变下面的句柄和事件
  const onValueChangeRef = useRef(onValueChange);
  onValueChangeRef.current = onValueChange;
  const notifyValue = useCallback(() => {
    fitHeight(textareaRef.current);
    onValueChangeRef.current?.(textareaRef.current?.value ?? '');
  }, []);
  const getBox = useCallback(() => textareaRef.current, []);
  const putPasted = useCallback(
    (value: string, caret: number) => {
      const el = textareaRef.current;
      if (!el) return;
      el.value = value;
      if (pane) setDraft(pane, value);
      notifyValue();
      el.focus();
      el.setSelectionRange(caret, caret);
    },
    [pane, notifyValue],
  );
  const paste = usePasteImages({ getBox, put: putPasted, disabled });

  // 0. 宽度变了（横竖屏、窗口缩放）字会重新折行，高度重量一次
  useEffect(() => {
    const onResize = () => fitHeight(textareaRef.current);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  // 1. 挂载或窗格切换时，从本地草稿恢复初始内容
  useLayoutEffect(() => {
    if (!pane || !textareaRef.current) return;
    const saved = getDraft(pane);
    if (saved) {
      textareaRef.current.value = saved;
    }
    notifyValue();
  }, [pane, notifyValue]);

  // 2. 监听外部 appendDraft 驱动的草稿更新
  useEffect(() => {
    if (!pane) return;
    const unsubscribe = subscribeDraft(pane, (updatedDraft) => {
      const el = textareaRef.current;
      if (el && el.value !== updatedDraft) {
        el.value = updatedDraft;
        notifyValue();
      }
    });
    return unsubscribe;
  }, [pane, notifyValue]);

  // 3. 提交处理函数：读取 DOM 值、去除空白、清空输入框并清除草稿
  const submit = useCallback(() => {
    const el = textareaRef.current;
    if (!el || disabled) return;
    const text = el.value.trim();
    if (!text) return;

    onSend(text);
    el.value = '';
    if (pane) {
      clearDraft(pane);
    }
    notifyValue();
  }, [disabled, onSend, pane, notifyValue]);

  // 4. 输入时同步至草稿缓存
  const handleInput = useCallback(
    (_e: FormEvent<HTMLTextAreaElement>) => {
      if (!textareaRef.current) return;
      if (pane) setDraft(pane, textareaRef.current.value);
      notifyValue();
    },
    [pane, notifyValue],
  );

  // 5. 组字生命周期监听
  const handleCompositionStart = useCallback(() => {
    composingRef.current = true;
  }, []);

  const handleCompositionEnd = useCallback(() => {
    composingRef.current = false;
    if (pane && textareaRef.current) {
      setDraft(pane, textareaRef.current.value);
    }
  }, [pane]);

  // 6. 按键监听：组字保护与回车规则
  const handleKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key !== 'Enter') return;

      // 多行模式下 Shift + Enter 换行
      if (multiline && e.shiftKey) {
        return;
      }

      // 回车不发送（屏幕键盘弹起时）：照常换行，不拦
      if (!enterSends) return;

      // 组字中按 Enter 不提交（三选一成立即返回）
      if (composingRef.current || e.nativeEvent.isComposing || e.keyCode === 229) {
        return;
      }

      e.preventDefault();
      submit();
    },
    [multiline, enterSends, submit],
  );

  // 7. 暴露外部命令句柄
  useImperativeHandle(
    forwardedRef,
    () => ({
      focus: () => textareaRef.current?.focus(),
      blur: () => textareaRef.current?.blur(),
      getValue: () => textareaRef.current?.value || '',
      setValue: (val: string) => {
        if (textareaRef.current) {
          textareaRef.current.value = val;
          if (pane) setDraft(pane, val);
          notifyValue();
        }
      },
      clear: () => {
        if (textareaRef.current) {
          textareaRef.current.value = '';
          if (pane) clearDraft(pane);
          notifyValue();
        }
      },
      getElement: () => textareaRef.current,
      submit,
      addImages: paste.addFiles,
    }),
    [pane, notifyValue, submit, paste.addFiles],
  );

  const containerClasses = className ? `compose-box ${className}` : 'compose-box';
  const displayRows = rows ?? (multiline ? 2 : 1);

  return (
    <div className={containerClasses} data-part="compose" style={{ flexWrap: 'wrap' }}>
      <textarea
        ref={textareaRef}
        id={id}
        className="compose-textarea"
        data-testid="compose-input"
        aria-label={ariaLabel}
        placeholder={placeholder}
        disabled={disabled}
        autoFocus={autoFocus}
        rows={displayRows}
        onInput={handleInput}
        onPaste={paste.onPaste}
        onKeyDown={handleKeyDown}
        onCompositionStart={handleCompositionStart}
        onCompositionEnd={handleCompositionEnd}
      />
      {showSendButton && (
        <button
          type="button"
          className="compose-send-btn"
          data-testid="compose-send-btn"
          disabled={disabled}
          onClick={submit}
        >
          {sendButtonText}
        </button>
      )}
      {paste.uploading ? (
        <p className="compose-note" role="status" style={{ flexBasis: '100%', margin: 0, fontSize: '15px' }}>
          正在上传图片…
        </p>
      ) : null}
      {paste.error ? (
        <p className="compose-note is-failed" role="status" style={{ flexBasis: '100%', margin: 0, fontSize: '15px' }}>
          {paste.error}
        </p>
      ) : null}
    </div>
  );
}

export const ComposeBox = memo(forwardRef<ComposeBoxHandle, ComposeBoxProps>(ComposeBoxImpl));
export default ComposeBox;
