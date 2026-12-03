/**
 * 浮层部件（包 Radix Popover，接 Layers）
 *
 * 规范：S12 验收标准：
 * - Esc 只关最上面一层：Radix 自己的 Esc 关闭被挡掉，统一交给 Layers。
 * - 关闭后焦点由 Radix 放回触发控件。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。部件不引用画面。
 */

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  type ReactNode,
} from 'react';
import * as RadixPopover from '@radix-ui/react-popover';
import { useLayers } from './Layers';

export interface PopoverProps {
  open: boolean;
  onOpenChange?: (open: boolean) => void;
  children: ReactNode;
}

/**
 * 浮层根：登记到 Layers，open 由调用方控制
 */
export function Popover({ open, onOpenChange, children }: PopoverProps) {
  const id = useId();
  const { registerLayer } = useLayers();
  const onOpenChangeRef = useRef(onOpenChange);

  useLayoutEffect(() => {
    onOpenChangeRef.current = onOpenChange;
  });

  // close 必须稳定，否则 Layers 的栈顺序会在重渲染时被打乱
  const closePopover = useCallback(() => {
    onOpenChangeRef.current?.(false);
  }, []);

  useEffect(() => {
    if (!open) return;
    return registerLayer({ id, close: closePopover });
  }, [open, id, registerLayer, closePopover]);

  return (
    <RadixPopover.Root
      open={open}
      onOpenChange={(next) => onOpenChangeRef.current?.(next)}
    >
      {children}
    </RadixPopover.Root>
  );
}

export interface PopoverTriggerProps {
  children: ReactNode;
  asChild?: boolean;
}

export function PopoverTrigger({ children, asChild }: PopoverTriggerProps) {
  return <RadixPopover.Trigger asChild={asChild}>{children}</RadixPopover.Trigger>;
}

export interface PopoverContentProps {
  children: ReactNode;
  ariaLabel?: string;
  className?: string;
  align?: 'start' | 'center' | 'end';
}

export function PopoverContent({ children, ariaLabel, className, align }: PopoverContentProps) {
  return (
    <RadixPopover.Portal>
      <RadixPopover.Content
        aria-label={ariaLabel}
        className={className}
        align={align}
        sideOffset={4}
        style={{ background: '#fff', color: '#000', zIndex: 1000 }}
        onEscapeKeyDown={(event) => {
          // Esc 只由 Layers 处理，Radix 不再自己关闭，避免一次按键关两层
          event.preventDefault();
        }}
      >
        {children}
      </RadixPopover.Content>
    </RadixPopover.Portal>
  );
}

export default Popover;
