/**
 * 全局焦点归还表与焦点圈调度
 *
 * 规范：按 S12 验收标准：
 * - 记录各弹层、抽屉、菜单打开时的触发控件，关闭时精确将焦点归还。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。部件不引用画面。
 */

/**
 * 类型守卫：验证节点为 HTMLElement
 */
export function isHtmlElement(node: unknown): node is HTMLElement {
  if (typeof HTMLElement !== 'undefined' && node instanceof HTMLElement) {
    return true;
  }
  return false;
}

const focusReturnTable = new Map<string, HTMLElement>();

/**
 * 刚刚被点的可聚焦控件。
 * WebKit（Safari）点按钮不会把焦点给按钮：点击当时 document.activeElement 是 body，
 * 弹层里再点嵌套的按钮时则是弹层本身。所以弹层打开时光看 activeElement 记不到触发控件，
 * 这里在捕获阶段记下点击的控件；之后任何元素获得焦点就作废，超过一秒也不再采信（不是同一次点击打开的）。
 */
const RECENT_CLICK_MS = 1000;
let recentClick: { element: HTMLElement; at: number } | null = null;
let clickTracking = false;

/** 登记点击追踪（只登记一次，浏览器环境才有） */
function trackClicks(): void {
  if (clickTracking || typeof document === 'undefined') return;
  clickTracking = true;
  document.addEventListener(
    'click',
    (event) => {
      const target = event.target;
      const control = isHtmlElement(target) ? target.closest(FOCUSABLE_SELECTOR) : null;
      recentClick = isHtmlElement(control) ? { element: control, at: Date.now() } : null;
    },
    true,
  );
  document.addEventListener(
    'focusin',
    () => {
      recentClick = null;
    },
    true,
  );
}

/** 刚点过的控件；没点过、点过太久、或已不在页面里返回 null */
function recentlyClicked(): HTMLElement | null {
  if (!recentClick) return null;
  const { element, at } = recentClick;
  if (Date.now() - at > RECENT_CLICK_MS || !element.isConnected) return null;
  return element;
}

/**
 * 登记弹层对应的打开元素；若未提供则取刚点的控件，没有就取当前 document.activeElement
 */
export function recordFocus(
  id: string,
  element?: HTMLElement | null,
): HTMLElement | null {
  if (element && isHtmlElement(element)) {
    focusReturnTable.set(id, element);
    return element;
  }
  const clicked = recentlyClicked();
  if (clicked) {
    focusReturnTable.set(id, clicked);
    return clicked;
  }
  if (typeof document !== 'undefined' && isHtmlElement(document.activeElement)) {
    focusReturnTable.set(id, document.activeElement);
    return document.activeElement;
  }
  return null;
}

/**
 * 获取指定弹层登记的焦点元素
 */
export function getFocusRecord(id: string): HTMLElement | null {
  return focusReturnTable.get(id) ?? null;
}

/**
 * 归还焦点并移除该弹层记录
 */
export function restoreFocus(id: string): boolean {
  const element = focusReturnTable.get(id);
  focusReturnTable.delete(id);
  if (element && typeof element.focus === 'function') {
    element.focus();
    return true;
  }
  return false;
}

/**
 * 清空所有焦点归还记录（常用于测试重置）
 */
export function clearAllFocusRecords(): void {
  focusReturnTable.clear();
  recentClick = null;
}

export const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"]):not([disabled])';

trackClicks();

/**
 * 获取容器内部所有可见、可获得焦点的元素
 */
export function getFocusableElements(container: HTMLElement | null): HTMLElement[] {
  if (!container) return [];
  const nodes = container.querySelectorAll(FOCUSABLE_SELECTOR);
  const elements: HTMLElement[] = [];
  for (let i = 0; i < nodes.length; i++) {
    const node = nodes[i];
    if (isHtmlElement(node) && node.getAttribute('aria-hidden') !== 'true') {
      elements.push(node);
    }
  }
  return elements;
}

/**
 * 聚焦容器内第一个可获焦控件
 */
export function focusFirst(container: HTMLElement | null): boolean {
  const elements = getFocusableElements(container);
  if (elements.length > 0) {
    const first = elements[0];
    if (first) {
      first.focus();
      return true;
    }
  }
  return false;
}
