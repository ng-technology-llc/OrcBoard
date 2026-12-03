# 清单四层与折叠部件 (`GroupedList`, `Row`, `useFold`)

本目录实现全站通用的「分组 → 行 → 展开 → 细节」四层清单部件与折叠状态持久化记忆能力。

## 排版四层规范

| 层级 | 名称 | 字号与字重 | 间距与样式约定 |
| --- | --- | --- | --- |
| Layer 1 | **区**（Section） | 22px 加粗（窄屏 ≤767px 为 20px） | 区之间间距 48px |
| Layer 2 | **段 / 分组**（Group） | 17px 加粗，前面是记号（● ▲ ◆ ✓ ✻ ○ –） | 段之间间距 32px；收起时折成一行「记号 段名 N 项 ▸」，展开超限时带「其余 N 项 ▸」/「收起 ▾」 |
| Layer 3 | **项 / 行**（Row） | 标题 17px **常规字重**，第二行 15px 常规字重 | 项之间细线分隔，上下各留白 8px；工人名/路径用等宽字体不加粗；项里唯一加粗的是状态词 |
| Layer 4 | **明细 / 细节**（Details） | 15px 常规字重 | 缩进 16px，左边一条细线；点击或键盘触发展开后展示 |

## 键盘与无障碍

- **展开与折叠键盘操作**：支持 `Enter` 与 `Space` 键展开或收起分组与条目明细。
- **焦点不跳**：展开或收起后焦点驻留在当前切换按钮或行头上，不发生焦点丢失或跳跃。
- **可点区域高度**：所有可点交互区域最小高度不小于 44px（`--hit` 规范）。

## 浏览器存储与展开记忆

- 展开状态统一使用 `useFold(screenId, rowId, defaultOpen)`。
- 底层写入浏览器 `localStorage` 中已登记的键 `orcboard.leadThreadOpen`（复合 key 如 `${screenId}:${rowId}`）。
- 页面整页刷新后，已展开或收起的状态完整保留。

## 组件入参规范

### 1. `GroupedList<T>`

```tsx
export interface GroupedListProps<T = unknown> {
  /** 画面标识，用于区分不同画面的展开记忆存储命名空间 */
  screenId?: string;
  /** 区标题（可选，Layer 1: 22px 加粗） */
  sectionTitle?: ReactNode;
  /** 分组列表（Layer 2: 段） */
  groups: ListGroup<T>[];
  /**
   * 空状态渲染内容（必填入参！未传时编译期类型检查报错）
   */
  empty: ReactNode;
  /** 默认条目渲染函数（若 ListGroup 未指定 renderItem 则使用） */
  renderItem?: (item: T, index: number, group: ListGroup<T>) => ReactNode;
  /** 是否把默认折起的分组并进上一组容器里（默认关） */
  joinFolded?: boolean;
  /** 根容器自定义样式类名 */
  className?: string;
}
```

> **注意**：`empty` 入参为必填（Required）。未传入空状态时 TypeScript 编译器将报错。`joinFolded` 默认为 `false`（各组各自成块）；设为 `true` 时，默认折起的分组会并入上一组的条目容器末尾作为最后一行，展开后条目仍接在同一块里。

### 2. `ListGroup<T>`

```tsx
export interface ListGroup<T = unknown> {
  id: string;
  /** 段名（17px 加粗） */
  title: ReactNode;
  /** 该段的记号（如 ● ▲ ◆ ✓ ✻ ○ – 等） */
  mark?: ReactNode;
  /** 分组包含的数据项 */
  items: T[];
  /** 默认是否展开（只展开当前相关的，其余折成一行） */
  defaultOpen?: boolean;
  /** 展开时最多显示条目数；超出部分折成「其余 N 项 ▸」/「收起 ▾」 */
  maxVisible?: number;
  /** 自定义折叠状态下的摘要行显示内容 */
  foldedSummary?: ReactNode | ((count: number) => ReactNode);
  /** 自定义条目渲染函数 */
  renderItem?: (item: T, index: number) => ReactNode;
}
```

### 3. `Row`

```tsx
export interface RowProps {
  id?: string;
  screenId?: string;
  /** 项标题（17px 常规字重） */
  title: ReactNode;
  /** 第二行信息（15px 常规字重） */
  sub?: ReactNode;
  /** 状态记号 */
  mark?: ReactNode;
  /** 状态词（项内唯一加粗文字） */
  status?: ReactNode;
  /** 右侧动作操作项 */
  action?: ReactNode;
  /** 明细 / 细节内容（Layer 4: 15px，缩进 16px，左侧细线） */
  details?: ReactNode;
  /** 子元素（可替代 details） */
  children?: ReactNode;
  /** 是否可展开折叠明细 */
  isExpandable?: boolean;
  /** 默认是否展开 */
  defaultExpanded?: boolean;
  /** 受控展开状态 */
  expanded?: boolean;
  /** 展开收起回调 */
  onToggle?: (expanded: boolean) => void;
  className?: string;
}
```

### 4. `useFold`

```tsx
function useFold(
  screenIdOrKey: string,
  rowIdOrDefaultOpen?: string | boolean,
  defaultOpen?: boolean,
): [boolean, () => void, (open: boolean) => void] & {
  isOpen: boolean;
  toggle: () => void;
  setIsOpen: (open: boolean) => void;
}
```

支持元组解构（`const [isOpen, toggle, setIsOpen] = useFold(...)`）与对象解构（`const { isOpen, toggle } = useFold(...)`）。

## 用到它的画面

后续所有包含四层清单结构的画面将统一接入本部件：

1. **项目页**（`screens/project`）：工单列表、各阶段分组展示与工单详情展开。
2. **工单页**（`screens/issues`）：按项目和进度分组的工单列表及筛选。
3. **闲置资源**（`screens/resources`）：按分组（可直接清理、无法自动判断）组织的闲置文件路径项与明细。
4. **CI 队列**（`screens/ci`）：运行中、最近完成、卡住运行的折叠列表。
5. **工作台现状栏与交办事项**（`screens/workbench/side`）：要你做的、进行中、已完成折叠行及工人明细。
6. **领队列表**（`screens/leads`）：各领队状态及工作区项。
7. **首页右栏**（`screens/home`）：进行中与上次查看之后折叠列表。
