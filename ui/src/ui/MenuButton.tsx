/**
 * 菜单按钮（#1632，docs/design/rules.md「部件」菜单按钮）：44 的圆按钮，点一下弹出几项。
 *
 * 用在发送框左边的「＋」（添加图片、润色）、答题卡和聊天页页头的「⋯」。
 * - 触发按钮就是 CircleButton：variant="circle" 白底浮起（放在页面底上），variant="plain" 透明底
 *   （放在白卡、胶囊发送框里，再浮一层就重了）。按钮上只有图标，aria-label 在类型上必填。
 * - 菜单是 ui/Menu.tsx：方向键、Home、End 移动，Esc 交给 Layers 关最上面一层，关掉后焦点回到这个按钮；
 *   打开时第一项得焦点。菜单项写 MenuItem（普通项）或 MenuCheckboxItem（开关项，点了菜单不关）。
 * - 开着还是关着由部件自己管；调用方只给菜单项。
 *
 * 菜单按需加载（#1696）：ui/Menu.tsx 带着 Radix DropdownMenu 和关层、焦点圈、锁滚动那一串库，
 * 它们和对话框在同一块（vite.config.ts 的 dialog 组），只有菜单打开才用到。答题卡在工作台首屏就有这个按钮，
 * 所以这里不静态引入 ui/Menu.tsx：没加载前先画一个一模一样的按钮（aria-haspopup、aria-expanded、data-state 照旧），
 * 指针按下或 Enter / 空格 / ↓（和 Radix 触发按钮同样的开法）时下载菜单、下载完直接开着出现；
 * 指针移上去或得焦点时先开始下载。挂上时菜单已加载的按钮直接用 Radix 的触发按钮；挂上时还没加载的，
 * 到自己第一次打开才换过去（只预加载不换，免得父级一重渲染按钮就换了节点、焦点丢掉）。
 * 菜单项 MenuItem 等也只是转一手：它们只在菜单开着时渲染，那时 ui/Menu.tsx 一定已经到了。
 *
 * 不变式：除 as const 外禁止一切类型断言。部件不引用画面。
 */

import { useState, type KeyboardEvent, type PointerEvent, type ReactNode } from 'react';
import { CircleButton } from './CircleButton';
import type { MenuCheckboxItemProps, MenuItemProps } from './Menu';

type MenuModule = typeof import('./Menu');

let menuModule: MenuModule | null = null;
let loading: Promise<MenuModule> | null = null;

/** 开始下载菜单（只下载一次；失败了下次再按时重试） */
function loadMenu(): Promise<MenuModule> {
  if (loading === null) {
    loading = import('./Menu').then(
      (mod) => {
        menuModule = mod;
        return mod;
      },
      (error: unknown) => {
        loading = null;
        throw error;
      },
    );
  }
  return loading;
}

function preload(): void {
  loadMenu().catch(() => undefined);
}

export interface MenuButtonProps {
  /** 读屏读出的名字，必填：按钮上没有字 */
  'aria-label': string;
  /** 22×22 的线条图标 */
  icon: ReactNode;
  /** circle：白底浮起的圆按钮；plain：透明底，放在白卡或发送框里 */
  variant?: 'circle' | 'plain';
  /** 菜单和按钮哪边对齐：按钮在左边用 start，在右边用 end */
  align?: 'start' | 'center' | 'end';
  disabled?: boolean;
  /** 给测试找按钮用 */
  'data-testid'?: string;
  /** MenuItem / MenuCheckboxItem / MenuSeparator */
  children: ReactNode;
}

const PLAIN_STYLE = { background: 'transparent', boxShadow: 'none' } as const;

/** 和 Radix DropdownMenu 触发按钮同样的开法：Enter、空格、↓ */
const OPEN_KEYS = ['Enter', ' ', 'ArrowDown'];

export function MenuButton({
  'aria-label': label,
  icon,
  variant = 'circle',
  align = 'start',
  disabled,
  'data-testid': testId,
  children,
}: MenuButtonProps) {
  const [open, setOpen] = useState(false);
  // 画哪一棵看本实例自己的状态，不看模块变量：预加载完成后若父级重渲染就换树，按钮会换成另一个节点、焦点掉到 body。
  // 挂上时已加载就一直用 Radix 那棵；否则本实例第一次打开时才换。
  const [m, setM] = useState<MenuModule | null>(menuModule);
  const style = variant === 'plain' ? PLAIN_STYLE : undefined;

  if (m === null) {
    const openSoon = () => {
      setOpen(true);
      loadMenu().then(
        (mod) => setM(() => mod),
        () => setOpen(false),
      );
    };
    return (
      <CircleButton
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={false}
        data-state="closed"
        data-disabled={disabled ? '' : undefined}
        data-testid={testId}
        disabled={disabled}
        style={style}
        onPointerEnter={preload}
        onFocus={preload}
        onPointerDown={(event: PointerEvent<HTMLButtonElement>) => {
          if (disabled || event.button !== 0 || event.ctrlKey) return;
          // 和 Radix 触发按钮一样挡掉默认动作：否则随后的 mousedown 会把焦点从菜单第一项拿走（WebKit）
          event.preventDefault();
          openSoon();
        }}
        onKeyDown={(event: KeyboardEvent<HTMLButtonElement>) => {
          if (disabled || !OPEN_KEYS.includes(event.key)) return;
          event.preventDefault();
          openSoon();
        }}
      >
        {icon}
      </CircleButton>
    );
  }

  return (
    <m.Menu open={open} onOpenChange={setOpen}>
      <m.MenuTrigger asChild>
        <CircleButton aria-label={label} data-testid={testId} disabled={disabled} style={style}>
          {icon}
        </CircleButton>
      </m.MenuTrigger>
      <m.MenuContent align={align}>{children}</m.MenuContent>
    </m.Menu>
  );
}

/** 普通菜单项（ui/Menu.tsx 的 MenuItem；菜单开着时它一定已经加载） */
export function MenuItem(props: MenuItemProps) {
  const m = menuModule;
  return m === null ? null : <m.MenuItem {...props} />;
}

/** 开关项（ui/Menu.tsx 的 MenuCheckboxItem） */
export function MenuCheckboxItem(props: MenuCheckboxItemProps) {
  const m = menuModule;
  return m === null ? null : <m.MenuCheckboxItem {...props} />;
}

/** 分隔（ui/Menu.tsx 的 MenuSeparator） */
export function MenuSeparator() {
  const m = menuModule;
  return m === null ? null : <m.MenuSeparator />;
}

export default MenuButton;
