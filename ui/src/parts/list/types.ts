import type { ReactNode } from 'react';

/**
 * 清单四层结构与折叠类型定义
 * 层级：区（Section）22px 加粗（窄屏 20px） → 段（Group）17px 加粗带记号 → 项（Row）17px 常规 → 明细（Details）15px 缩进 16
 */

export interface RowProps {
  /** 条目唯一标识（用于在屏幕空间下记忆展开状态） */
  id?: string;
  /** 画面标识（命名空间） */
  screenId?: string;
  /** 项的标题（17px 常规字重） */
  title: ReactNode;
  /** 第二行信息（15px 常规字重，工人名、路径等用等宽字体不加粗） */
  sub?: ReactNode;
  /** 状态记号（如 ●、▲、◆、✓、✻、○、– 等） */
  mark?: ReactNode;
  /** 状态词（项里唯一加粗的内容，font-weight: 600） */
  status?: ReactNode;
  /** 右侧动作或附加控件 */
  action?: ReactNode;
  /** 明细 / 细节内容（点开才出现，缩进 16px、左边细线、15px） */
  details?: ReactNode;
  /** 子元素（可作为明细呈现） */
  children?: ReactNode;
  /** 是否可展开折叠明细。提供 details 或 children 时默认为 true */
  isExpandable?: boolean;
  /** 默认展开状态 */
  defaultExpanded?: boolean;
  /** 受控展开状态 */
  expanded?: boolean;
  /** 展开/收起变化回调 */
  onToggle?: (expanded: boolean) => void;
  className?: string;
}

export interface ListGroup<T = unknown> {
  id: string;
  /** 段名（17px 加粗） */
  title: ReactNode;
  /** 这一段的记号（如 ● ▲ ◆ ✓ ✻ ○ –） */
  mark?: ReactNode;
  /** 该分组下的数据条目 */
  items: T[];
  /** 默认是否展开（只展开当前相关的，其余折成一行） */
  defaultOpen?: boolean;
  /** 展开时最多显示的条目数；超出部分折成「其余 N 项 ▸」/「收起 ▾」 */
  maxVisible?: number;
  /** 自定义收起时的单行摘要文字或元素 */
  foldedSummary?: ReactNode | ((count: number) => ReactNode);
  /** 自定义条目渲染函数 */
  renderItem?: (item: T, index: number) => ReactNode;
}

export interface GroupedListProps<T = unknown> {
  /** 画面 ID（用于展开折叠记忆在浏览器存储中的命名空间） */
  screenId?: string;
  /** 区标题（可选，Layer 1: 区 22px 加粗，窄屏 20px） */
  sectionTitle?: ReactNode;
  /** 分组列表（Layer 2: 段） */
  groups: ListGroup<T>[];
  /** 空状态（必填入参！未传时类型检查不通过） */
  empty: ReactNode;
  /** 统一的条目渲染函数（各 Group 未提供 renderItem 时使用） */
  renderItem?: (item: T, index: number, group: ListGroup<T>) => ReactNode;
  /** 是否把默认折起的分组并进上一组容器里（默认关） */
  joinFolded?: boolean;
  className?: string;
}

export interface FoldRowProps {
  id?: string;
  /** 段名（17px 加粗） */
  title: ReactNode;
  /** 记号 */
  mark?: ReactNode;
  /** 条目数量（N 项） */
  count: number;
  /** 点击或按键展开回调 */
  onExpand: () => void;
  /** 自定义摘要内容 */
  summary?: ReactNode;
  className?: string;
}

export interface MoreListProps {
  id?: string;
  count: number;
  isExpanded: boolean;
  onToggle: () => void;
  className?: string;
}
