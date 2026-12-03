/**
 * 画面按需加载失败原位容灾提示
 *
 * 规范：按需加载的画面文件 404 时原位出「这一页没加载出来」和「重试」，放在主区居中的一张卡里（#1636）。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { Component, type ReactNode, type ErrorInfo } from 'react';

export interface LoadErrorProps {
  error?: Error | null;
  onRetry?: () => void;
}

export function LoadError({ onRetry }: LoadErrorProps) {
  function handleRetry() {
    if (onRetry) {
      onRetry();
    } else if (typeof window !== 'undefined') {
      window.location.reload();
    }
  }

  return (
    <div role="alert" data-load-error="true" className="card shell-note">
      <p className="shell-note__title">这一页没加载出来</p>
      <button type="button" className="shell-note__btn" onClick={handleRetry}>
        重试
      </button>
    </div>
  );
}

export interface LoadErrorBoundaryProps {
  children: ReactNode;
  fallback?: ReactNode;
  onRetry?: () => void;
}

interface LoadErrorBoundaryState {
  hasError: boolean;
  error: Error | null;
}

export class LoadErrorBoundary extends Component<
  LoadErrorBoundaryProps,
  LoadErrorBoundaryState
> {
  override state: LoadErrorBoundaryState = {
    hasError: false,
    error: null,
  };

  static getDerivedStateFromError(error: Error): LoadErrorBoundaryState {
    return { hasError: true, error };
  }

  override componentDidCatch(error: Error, _errorInfo: ErrorInfo): void {
    // 画面渲染出错：除了原位写「这一页没加载出来」，也交给外壳顶上的「页面显示出错」横幅（B-shell-031）
    if (typeof window !== 'undefined' && typeof window.reportError === 'function') {
      window.reportError(error);
    }
  }

  handleRetry = () => {
    this.setState({ hasError: false, error: null });
    if (this.props.onRetry) {
      this.props.onRetry();
    }
  };

  override render(): ReactNode {
    if (this.state.hasError) {
      if (this.props.fallback) {
        return this.props.fallback;
      }
      return <LoadError error={this.state.error} onRetry={this.handleRetry} />;
    }
    return this.props.children;
  }
}

export default LoadError;
