/**
 * 胶囊发送框（#1638，docs/design/rules.md「部件」胶囊发送框）：聊天页手机和宽屏共用这一个部件。
 *
 * 样子：白底整圆角、浮起阴影，手机 52 高、宽屏 56 高；左边「＋」菜单（添加图片、润色开关），
 * 中间输入框（可打字框部件 ComposeBox：回车规则、组字保护、草稿、粘贴图片、随字长高都归它），
 * 右边 44 的圆形发送键（空框灰底停用，有字黑底白箭头）。字多了框跟着长，长高后圆角收成 26。
 * 框上方放调用方给的东西（引用片段、「整理稿」标签），框下方一行：调用方给的状态句优先，
 * 没有状态句时，输入框有焦点才显示回车提示（触屏不给提示，由调用方传空串）。
 *
 * 整理中（busy）右边换成「✻ 取消整理」：要写字才说得清，所以是一个胶囊按钮，不是圆键。
 * 发什么、怎么整理由调用方管：回车走 onSend（部件随后清框），点发送键走 onSendClick。
 *
 * 不变式：除 as const 外禁止一切类型断言；部件不引用画面。
 */

import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react';
import type { ChangeEvent, FocusEvent, ReactNode, Ref } from 'react';
import { ComposeBox } from './ComposeBox';
import type { ComposeBoxHandle } from './ComposeBox';
import { MenuButton, MenuCheckboxItem, MenuItem } from '../../ui/MenuButton';
import './capsule.css';

export interface ComposeCapsuleProps {
  /** phone：52 高；wide：56 高、最宽 720 居中 */
  size: 'phone' | 'wide';
  /** 输入框的 DOM 编号 */
  id: string;
  /** 草稿按窗格存（见 ComposeBox） */
  pane?: string;
  placeholder: string;
  ariaLabel: string;
  /** 停用输入框（整理中；手机断线） */
  inputDisabled?: boolean;
  /** 停用发送键（断线）；框里没字时发送键本来就是停用的 */
  sendDisabled?: boolean;
  /** 回车是否发送（屏幕键盘弹起时为 false） */
  enterSends?: boolean;
  /** 回车发送：交出框里去掉首尾空白的字，部件随后清框 */
  onSend: (text: string) => void;
  /** 点发送键 */
  onSendClick: () => void;
  /** 发送键另加的类名（各页旧用例按它找发送键） */
  sendClassName?: string;
  /** 整理中：右边换成「✻ 取消整理」 */
  busy?: { onCancel: () => void } | null;
  tidyOn: boolean;
  onTidyChange: (on: boolean) => void;
  tidyDisabled?: boolean;
  /** 停用整个「＋」 */
  plusDisabled?: boolean;
  /** 停用「添加图片」（断线时传不上去） */
  imageDisabled?: boolean;
  /** 回车提示：只在输入框有焦点时显示；触屏传空串 */
  hint?: string;
  /** 框下方的状态句（有就不显示回车提示） */
  note?: ReactNode;
  noteFailed?: boolean;
  /** 框上方：引用片段、「整理稿」标签 */
  above?: ReactNode;
  className?: string;
  'data-testid'?: string;
}

function PlusIcon() {
  return (
    <svg viewBox="0 0 22 22" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
      <path d="M11 4v14M4 11h14" strokeLinecap="round" />
    </svg>
  );
}

function ArrowIcon() {
  return (
    <svg viewBox="0 0 22 22" fill="none" stroke="currentColor" strokeWidth="2.2" aria-hidden="true">
      <path d="M11 18V4M5 10l6-6 6 6" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

/** 一行时输入框的高（上下 11 加一行 22，见 capsule.css）；比它高就算长高了 */
const ONE_LINE = 44;

function ComposeCapsuleImpl(props: ComposeCapsuleProps, ref: Ref<ComposeBoxHandle>) {
  const {
    size,
    id,
    pane,
    placeholder,
    ariaLabel,
    inputDisabled = false,
    sendDisabled = false,
    enterSends = true,
    onSend,
    onSendClick,
    sendClassName = '',
    busy = null,
    tidyOn,
    onTidyChange,
    tidyDisabled = false,
    plusDisabled = false,
    imageDisabled = false,
    hint = '',
    note = null,
    noteFailed = false,
    above = null,
    className = '',
    'data-testid': testId,
  } = props;

  const boxRef = useRef<ComposeBoxHandle | null>(null);
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [hasText, setHasText] = useState(false);
  const [grown, setGrown] = useState(false);
  const [focused, setFocused] = useState(false);

  // 句柄转给里面的输入框：每次调用时才取，输入框换了节点也对得上
  useImperativeHandle(
    ref,
    () => ({
      focus: () => boxRef.current?.focus(),
      blur: () => boxRef.current?.blur(),
      getValue: () => boxRef.current?.getValue() ?? '',
      setValue: (value: string) => boxRef.current?.setValue(value),
      clear: () => boxRef.current?.clear(),
      getElement: () => boxRef.current?.getElement() ?? null,
      submit: () => boxRef.current?.submit(),
      addImages: (files: readonly File[]) => boxRef.current?.addImages(files),
    }),
    [],
  );

  // 长高了没有：量输入框自己的高（打字、粘贴、草稿并入、外部 setValue、发出、宽度变了都会变）
  const measure = useCallback(() => {
    const el = boxRef.current?.getElement();
    setGrown(el ? el.offsetHeight > ONE_LINE + 1 : false);
  }, []);
  useEffect(() => {
    const el = boxRef.current?.getElement();
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [measure]);

  const onValueChange = useCallback(
    (value: string) => {
      setHasText(value.trim() !== '');
      measure();
    },
    [measure],
  );

  // 焦点进出输入框（胶囊里的按钮拿到焦点不算）
  const onFocus = useCallback((e: FocusEvent) => {
    if (e.target instanceof HTMLTextAreaElement) setFocused(true);
  }, []);
  const onBlur = useCallback((e: FocusEvent) => {
    if (e.target instanceof HTMLTextAreaElement) setFocused(false);
  }, []);

  const onPicked = useCallback((e: ChangeEvent<HTMLInputElement>) => {
    const files = Array.from(e.currentTarget.files ?? []).filter((f) => f.type.startsWith('image/'));
    // 清掉选中的文件：同一张图可以再选一次
    e.currentTarget.value = '';
    if (files.length > 0) boxRef.current?.addImages(files);
  }, []);

  // 回车提示只在输入框有焦点时看得见；不在焦点时那一行的位置照样留着（visibility），
  // 否则点发送键那一下输入框先失焦、提示行收起、胶囊往下挪，松手时已不在键上，这一下点击就丢了
  const hintHidden = note === null && !focused;
  const classes = ['cmp', className].filter(Boolean).join(' ');

  return (
    <div className={classes} data-size={size}>
      {above}
      <div
        className="cmp-capsule"
        data-testid={testId ?? 'compose-capsule'}
        data-grown={grown ? 'true' : undefined}
        onFocus={onFocus}
        onBlur={onBlur}
      >
        <MenuButton
          aria-label="添加图片、润色"
          icon={<PlusIcon />}
          variant="plain"
          disabled={plusDisabled}
          data-testid="compose-plus"
        >
          <MenuItem disabled={imageDisabled} onSelect={() => fileRef.current?.click()}>
            添加图片
          </MenuItem>
          <MenuCheckboxItem checked={tidyOn} disabled={tidyDisabled} onCheckedChange={onTidyChange}>
            润色
          </MenuCheckboxItem>
        </MenuButton>
        <ComposeBox
          ref={boxRef}
          id={id}
          pane={pane}
          className="cmp-box"
          disabled={inputDisabled}
          showSendButton={false}
          placeholder={placeholder}
          ariaLabel={ariaLabel}
          rows={1}
          enterSends={enterSends}
          onValueChange={onValueChange}
          onSend={onSend}
        />
        {busy ? (
          <button type="button" className={`cmp-cancel ${sendClassName} is-busy`.trim()} onClick={busy.onCancel}>
            <span className="glyph-spinning" data-spinning="true">✻</span> 取消整理
          </button>
        ) : (
          <button
            type="button"
            className={`cmp-send ${sendClassName}`.trim()}
            aria-label="发送"
            disabled={sendDisabled || !hasText}
            onClick={onSendClick}
          >
            <ArrowIcon />
          </button>
        )}
      </div>
      <input
        ref={fileRef}
        type="file"
        accept="image/*"
        multiple
        hidden
        data-testid="compose-image-input"
        onChange={onPicked}
      />
      {note !== null ? (
        <p className={`cmp-note${noteFailed ? ' is-failed' : ''}`} role="status">
          {note}
        </p>
      ) : hint ? (
        <p className="cmp-note cmp-hint" data-shown={hintHidden ? 'false' : 'true'} aria-hidden={hintHidden ? 'true' : undefined}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

export const ComposeCapsule = forwardRef<ComposeBoxHandle, ComposeCapsuleProps>(ComposeCapsuleImpl);
export default ComposeCapsule;
