/**
 * 全局弹层与 Esc 优先级管理器
 *
 * 规范：Esc 一次退一层（docs/design/router.md 与 B-shell-9505）：
 * 1. 输入框里：输入法正在组合时 Esc 归输入法；常规按 Esc 时输入框失焦，不关闭弹层、不换页。
 * 2. 有打开的临时层（菜单、更多抽屉、侧栏、确认框等）：关掉最上面一层，焦点回到打开它的控件。
 * 3. 都没有：执行看板内后退；无历史时退回首页；已在首页什么都不做，永远不跳出看板。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import {
  createContext,
  useContext,
  useRef,
  useCallback,
  useEffect,
  type ReactNode,
} from 'react';

export interface LayerItem {
  id: string;
  close: () => void;
  returnFocusTo?: HTMLElement | null;
}

export interface LayersContextValue {
  registerLayer: (layer: LayerItem) => () => void;
  popTopLayer: () => boolean;
  hasOpenLayers: () => boolean;
}

const LayersContext = createContext<LayersContextValue | null>(null);

let globalEscNavigateHandler: (() => void) | null = null;

export function setLayersEscNavigateHandler(handler: (() => void) | null): void {
  globalEscNavigateHandler = handler;
}

export function isInputElement(el: Element | null): boolean {
  if (!el) return false;
  const tag = el.tagName.toUpperCase();
  if (tag === 'INPUT' || tag === 'TEXTAREA') {
    return true;
  }
  if (el.getAttribute('contenteditable') === 'true') {
    return true;
  }
  return false;
}

export interface LayersProviderProps {
  children: ReactNode;
  onNavigateBack?: () => void;
}

export function LayersProvider({ children, onNavigateBack }: LayersProviderProps) {
  const stackRef = useRef<LayerItem[]>([]);

  useEffect(() => {
    if (onNavigateBack) {
      setLayersEscNavigateHandler(onNavigateBack);
    }
    return () => {
      setLayersEscNavigateHandler(null);
    };
  }, [onNavigateBack]);

  const popTopLayer = useCallback((): boolean => {
    const stack = stackRef.current;
    if (stack.length === 0) {
      return false;
    }
    const top = stack.pop();
    if (!top) return false;
    top.close();
    if (top.returnFocusTo && typeof top.returnFocusTo.focus === 'function') {
      top.returnFocusTo.focus();
    }
    return true;
  }, []);

  const registerLayer = useCallback((layer: LayerItem): (() => void) => {
    stackRef.current.push(layer);
    return () => {
      stackRef.current = stackRef.current.filter((item) => item !== layer);
    };
  }, []);

  const hasOpenLayers = useCallback((): boolean => {
    return stackRef.current.length > 0;
  }, []);

  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key !== 'Escape' && event.key !== 'Esc') {
        return;
      }
      if (event.isComposing || event.keyCode === 229) {
        return;
      }

      // 1. 输入框获焦判定
      const activeEl = document.activeElement;
      if (isInputElement(activeEl)) {
        event.preventDefault();
        if (activeEl && 'blur' in activeEl && typeof activeEl.blur === 'function') {
          activeEl.blur();
        }
        return;
      }

      // 2. 临时弹层关闭
      if (stackRef.current.length > 0) {
        event.preventDefault();
        popTopLayer();
        return;
      }

      // 3. 看板内历史后退
      if (globalEscNavigateHandler) {
        event.preventDefault();
        globalEscNavigateHandler();
      }
    }

    window.addEventListener('keydown', handleKeyDown);
    return () => {
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [popTopLayer]);

  const contextValue: LayersContextValue = {
    registerLayer,
    popTopLayer,
    hasOpenLayers,
  };

  return (
    <LayersContext.Provider value={contextValue}>
      {children}
    </LayersContext.Provider>
  );
}

export function useLayers(): LayersContextValue {
  const ctx = useContext(LayersContext);
  if (!ctx) {
    return {
      registerLayer: () => () => {},
      popTopLayer: () => false,
      hasOpenLayers: () => false,
    };
  }
  return ctx;
}

export interface UseRegisterLayerOptions {
  id: string;
  isOpen: boolean;
  close: () => void;
  returnFocusTo?: HTMLElement | null;
}

export function useRegisterLayer({
  id,
  isOpen,
  close,
  returnFocusTo,
}: UseRegisterLayerOptions): void {
  const { registerLayer } = useLayers();

  useEffect(() => {
    if (!isOpen) return;
    const unregister = registerLayer({
      id,
      close,
      returnFocusTo,
    });
    return () => {
      unregister();
    };
  }, [id, isOpen, close, returnFocusTo, registerLayer]);
}

export default LayersProvider;
