/**
 * 菜单部件（包 Radix DropdownMenu，接 Layers）
 *
 * 规范：S12 验收标准：
 * - 菜单用 role=menu；方向键、Home、End 在菜单内移动（Radix 原生提供）。
 * - Esc 只关最上面一层：Radix 自己的 Esc 关闭被挡掉，统一交给 Layers。
 * - Tab 收起菜单，焦点回到触发它的控件（Radix 的归还焦点）。
 * - 打开时焦点落在第一项（键盘和点按都一样；Radix 点按打开时只聚焦菜单本身，这里补上）。
 * - 样子（#1632，docs/design/rules.md「部件」菜单按钮）：白底 16 圆角浮起，菜单项 ≥ 44 高、17 字；
 *   开关项 MenuCheckboxItem 是 role=menuitemcheckbox 加 aria-checked，点了只切换、菜单不关。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。部件不引用画面。
 */

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type RefObject,
  type ReactNode,
} from 'react';
import * as RadixMenu from '@radix-ui/react-dropdown-menu';
import { useLayers } from './Layers';

interface MenuContextValue {
  close: () => void;
}

const MenuContext = createContext<MenuContextValue | null>(null);

export interface MenuProps {
  open: boolean;
  onOpenChange?: (open: boolean) => void;
  children: ReactNode;
}

/**
 * 菜单根：登记到 Layers，open 由调用方控制
 */
export function Menu({ open, onOpenChange, children }: MenuProps) {
  const id = useId();
  const { registerLayer } = useLayers();
  const onOpenChangeRef = useRef(onOpenChange);

  useLayoutEffect(() => {
    onOpenChangeRef.current = onOpenChange;
  });

  // close 必须稳定，否则 Layers 的栈顺序会在重渲染时被打乱
  const closeMenu = useCallback(() => {
    onOpenChangeRef.current?.(false);
  }, []);

  useEffect(() => {
    if (!open) return;
    return registerLayer({ id, close: closeMenu });
  }, [open, id, registerLayer, closeMenu]);

  return (
    <MenuContext.Provider value={{ close: closeMenu }}>
      <RadixMenu.Root
        open={open}
        onOpenChange={(next) => onOpenChangeRef.current?.(next)}
      >
        {children}
      </RadixMenu.Root>
    </MenuContext.Provider>
  );
}

export interface MenuTriggerProps {
  children: ReactNode;
  asChild?: boolean;
}

export function MenuTrigger({ children, asChild }: MenuTriggerProps) {
  return <RadixMenu.Trigger asChild={asChild}>{children}</RadixMenu.Trigger>;
}

export interface MenuContentProps {
  children: ReactNode;
  className?: string;
  align?: 'start' | 'center' | 'end';
}

const CONTENT_STYLE: CSSProperties = {
  boxSizing: 'border-box',
  minWidth: '200px',
  maxWidth: 'calc(100vw - 2 * var(--sp-4))',
  padding: 'var(--sp-2)',
  borderRadius: 'var(--r-control)',
  background: 'var(--surface)',
  color: 'var(--ink)',
  boxShadow: 'var(--shadow-card)',
  zIndex: 1000,
};

/**
 * 菜单一出现就把焦点放到第一个能选的项上。
 * Radix 只在键盘打开时这样做，点按打开时只聚焦菜单本身；DropdownMenu 又不开放 onOpenAutoFocus。
 * 子组件的 effect 比 Radix FocusScope（它是祖先）的先跑：这里先把焦点放进菜单，
 * FocusScope 看到菜单里已有焦点就不再改动。
 */
function FocusFirstItem({ contentRef }: { contentRef: RefObject<HTMLDivElement | null> }) {
  useEffect(() => {
    const first = contentRef.current?.querySelector<HTMLElement>(
      '[role^="menuitem"]:not([data-disabled])',
    );
    first?.focus({ preventScroll: true });
  }, [contentRef]);
  return null;
}

export function MenuContent({ children, className, align }: MenuContentProps) {
  const menu = useContext(MenuContext);
  const contentRef = useRef<HTMLDivElement>(null);
  return (
    <RadixMenu.Portal>
      <RadixMenu.Content
        ref={contentRef}
        className={className}
        align={align}
        sideOffset={4}
        collisionPadding={16}
        style={CONTENT_STYLE}
        onEscapeKeyDown={(event) => {
          // Esc 只由 Layers 处理，Radix 不再自己关闭，避免一次按键关两层
          event.preventDefault();
        }}
        onKeyDown={(event) => {
          if (event.key === 'Tab') {
            // Tab 收起菜单；焦点由 Radix 放回触发控件
            event.preventDefault();
            menu?.close();
          }
        }}
      >
        <FocusFirstItem contentRef={contentRef} />
        {children}
      </RadixMenu.Content>
    </RadixMenu.Portal>
  );
}

/**
 * 菜单项的样子：整行 ≥ 44 高，17 字；得焦点（方向键或鼠标移上去，Radix 都会把焦点移到项上）时 --fill-2 底
 */
function itemStyle(focused: boolean, disabled: boolean | undefined): CSSProperties {
  return {
    boxSizing: 'border-box',
    display: 'flex',
    alignItems: 'center',
    gap: 'var(--sp-3)',
    minHeight: 'var(--hit)',
    padding: '10px var(--sp-3)',
    borderRadius: 'var(--r-item)',
    background: focused ? 'var(--fill-2)' : 'transparent',
    color: disabled ? 'var(--ink-3)' : 'var(--ink)',
    fontSize: 'var(--fs-body)',
    lineHeight: 'var(--lh-body)',
    outline: 'none',
    cursor: disabled ? 'default' : 'pointer',
    userSelect: 'none',
  };
}

function useFocused() {
  const [focused, setFocused] = useState(false);
  return {
    focused,
    onFocus: () => setFocused(true),
    onBlur: () => setFocused(false),
  };
}

export interface MenuItemProps {
  children: ReactNode;
  disabled?: boolean;
  onSelect?: () => void;
}

export function MenuItem({ children, disabled, onSelect }: MenuItemProps) {
  const { focused, onFocus, onBlur } = useFocused();
  return (
    <RadixMenu.Item
      disabled={disabled}
      onSelect={onSelect}
      onFocus={onFocus}
      onBlur={onBlur}
      style={itemStyle(focused, disabled)}
    >
      {children}
    </RadixMenu.Item>
  );
}

export interface MenuCheckboxItemProps {
  children: ReactNode;
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  disabled?: boolean;
}

function CheckMark({ checked }: { checked: boolean }) {
  return (
    <svg
      viewBox="0 0 22 22"
      width="22"
      height="22"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.8"
      aria-hidden="true"
      style={{ flex: 'none', marginLeft: 'auto', visibility: checked ? 'visible' : 'hidden' }}
    >
      <path d="M5 11.5l4 4 8-9" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

/**
 * 开关项：点了切换 checked，菜单不关（Owner 可以连着切几项）；行尾勾号只是样子，状态由 aria-checked 读出
 */
export function MenuCheckboxItem({
  children,
  checked,
  onCheckedChange,
  disabled,
}: MenuCheckboxItemProps) {
  const { focused, onFocus, onBlur } = useFocused();
  return (
    <RadixMenu.CheckboxItem
      checked={checked}
      onCheckedChange={(next) => onCheckedChange(next === true)}
      onSelect={(event) => event.preventDefault()}
      disabled={disabled}
      onFocus={onFocus}
      onBlur={onBlur}
      style={itemStyle(focused, disabled)}
    >
      <span style={{ flex: '1 1 auto', minWidth: 0, overflowWrap: 'anywhere' }}>{children}</span>
      <CheckMark checked={checked} />
    </RadixMenu.CheckboxItem>
  );
}

export function MenuSeparator() {
  return (
    <RadixMenu.Separator
      style={{ height: 'var(--sp-2)', margin: 0 }}
    />
  );
}

export default Menu;
