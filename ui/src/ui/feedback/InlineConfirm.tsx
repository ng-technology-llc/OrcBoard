/**
 * 原位确认部件
 *
 * 确认出现在被点击的按钮原位，写清会失去什么。
 * 确认中登记成层级（ui/Layers）里最上面的一层：Esc 先收起确认、焦点回到触发按钮，
 * 不被当成后退，也不连带关掉下面的弹层（#2470）。点后 450 毫秒内同一块的点击不生效。
 * 断线时按钮停用并写原因。
 * 不变式：没有类型断言（as const 除外）。部件不引用画面。没有任何成功提示条。
 */

import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { getFocusableElements } from '../focus';
import { useRegisterLayer } from '../Layers';
import styles from './InlineConfirm.module.css';

export interface InlineConfirmProps {
  message: string;
  confirmText?: string;
  cancelText?: string;
  onConfirm: () => void | Promise<void>;
  onCancel?: () => void;
  disabled?: boolean;
  disabledReason?: string | null;
  className?: string;
  children: ReactNode;
  cooldownMs?: number;
  'data-testid'?: string;
}

export const DEFAULT_CONFIRM_COOLDOWN_MS = 450;

export function InlineConfirm({
  message,
  confirmText = '确认',
  cancelText = '取消',
  onConfirm,
  onCancel,
  disabled = false,
  disabledReason,
  className,
  children,
  cooldownMs = DEFAULT_CONFIRM_COOLDOWN_MS,
  'data-testid': testId = 'inline-confirm',
}: InlineConfirmProps) {
  const [isConfirming, setIsConfirming] = useState<boolean>(false);
  const [isPending, setIsPending] = useState<boolean>(false);
  const lastOpenAtRef = useRef<number>(0);
  const lastConfirmAtRef = useRef<number>(0);
  const rootRef = useRef<HTMLDivElement>(null);

  const handleStartConfirm = useCallback(() => {
    if (disabled || isPending) return;
    const now = Date.now();
    if (now - lastOpenAtRef.current < cooldownMs) return;
    lastOpenAtRef.current = now;
    setIsConfirming(true);
  }, [cooldownMs, disabled, isPending]);

  // 收起确认后把焦点还给重新挂上的触发按钮（确认中它已卸载，不能在收起前直接给）
  const refocusTriggerRef = useRef<boolean>(false);
  const triggerRef = useRef<HTMLSpanElement>(null);
  // handleCancel 也是登记层的 close，要稳定，否则重渲染会重新登记、打乱层级栈的顺序
  const onCancelRef = useRef(onCancel);
  useEffect(() => {
    onCancelRef.current = onCancel;
  }, [onCancel]);

  const handleCancel = useCallback(() => {
    refocusTriggerRef.current = true;
    setIsConfirming(false);
    onCancelRef.current?.();
  }, []);

  useEffect(() => {
    if (isConfirming || !refocusTriggerRef.current) return;
    refocusTriggerRef.current = false;
    getFocusableElements(triggerRef.current)[0]?.focus();
  }, [isConfirming]);

  const layerId = `inline-confirm-${useId()}`;
  useRegisterLayer({ id: layerId, isOpen: isConfirming, close: handleCancel });

  const handleExecuteConfirm = useCallback(async () => {
    if (isPending) return;
    const now = Date.now();
    if (now - lastConfirmAtRef.current < cooldownMs) return;
    lastConfirmAtRef.current = now;
    setIsPending(true);
    try {
      await onConfirm();
    } finally {
      setIsPending(false);
      setIsConfirming(false);
    }
  }, [cooldownMs, isPending, onConfirm]);

  let rootClass = styles.root;
  if (className) {
    rootClass = `${styles.root} ${className}`;
  }

  if (isConfirming) {
    return (
      <div
        ref={rootRef}
        className={rootClass}
        data-testid={`${testId}-box`}
      >
        <div className={styles.confirmBox}>
          <span className={styles.message} data-testid={`${testId}-message`}>
            {message}
          </span>
          <button
            type="button"
            className={styles.confirmBtn}
            onClick={handleExecuteConfirm}
            disabled={isPending}
            data-testid={`${testId}-confirm-button`}
          >
            {confirmText}
          </button>
          <button
            type="button"
            className={styles.cancelBtn}
            onClick={handleCancel}
            disabled={isPending}
            data-testid={`${testId}-cancel-button`}
          >
            {cancelText}
          </button>
        </div>
      </div>
    );
  }

  return (
    <div ref={rootRef} className={rootClass} data-testid={testId}>
      <span ref={triggerRef} onClick={handleStartConfirm} role="presentation">
        {children}
      </span>
      {disabled && disabledReason && (
        <span className={styles.reason} data-testid={`${testId}-disabled-reason`}>
          {disabledReason}
        </span>
      )}
    </div>
  );
}

export default InlineConfirm;
