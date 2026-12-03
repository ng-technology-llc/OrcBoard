# 弹层部件 (Menu、Popover)

本目录的组件源码在 `ui/src/ui/`：`Menu.tsx`、`Popover.tsx`。两者包 Radix，接全站的 `Layers.tsx`（Esc 栈）和 `focus.ts`（焦点归还表），宽度读法经 `useWidth.ts`。本目录只放测试页示例和端到端用例。

## 设计原则

1. **Esc 一次只关一层**：Radix 自己的 Esc 关闭被挡掉，统一由 `LayersProvider` 处理。输入框里先按 Esc 只失焦；再按才关最上面一层。
2. **焦点归还**：菜单和浮层关闭后由 Radix 放回触发控件。
3. **键盘**：菜单的方向键、Home、End 由 Radix 原生提供；菜单里 Tab 收起菜单。
4. **无单键快捷键**，不出现页脚说明。

## 入参说明

### 1. `LayersProvider`（`../Layers.tsx`）

| 属性 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `children` | `ReactNode` | 是 | 整个应用或测试页的子树。没有它，这两个部件不会响应 Esc 栈。 |
| `onNavigateBack` | `() => void` | 否 | 无弹层打开时按 Esc 执行的看板内后退。 |

### 2. `Menu`

| 属性 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `open` | `boolean` | 是 | - | 是否打开 |
| `onOpenChange` | `(open: boolean) => void` | 否 | `undefined` | 关闭时回调 |

`MenuTrigger`（`asChild` 可选）、`MenuContent`（`align`；菜单的可访问名由 Radix 设为触发控件的名字，不另设）、`MenuItem`（`onSelect`、`disabled`）、`MenuSeparator`。

### 3. `Popover`

| 属性 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `open` | `boolean` | 是 | - | 是否打开 |
| `onOpenChange` | `(open: boolean) => void` | 否 | `undefined` | 关闭时回调 |

`PopoverTrigger`（`asChild` 可选）、`PopoverContent`（`ariaLabel`、`align`）。

## 用到它的画面

暂无。本单只提供部件；后续画面（工作台、详情、模型设置等）各自接入。

## 测试

- 单元：`../Menu.test.tsx`（jsdom）；Esc 一次退一层、关后焦点归还测的是在用的面板 `ui/Sheet`，见 `esc-focus.test.tsx`。
- 端到端：`overlay.e2e.ts`，挂载于 `/parts.html#overlay`，1440 和 390 两个宽度各跑一遍。
- 示例页：`demo.tsx`，挂载于 `/parts.html#overlay`。
