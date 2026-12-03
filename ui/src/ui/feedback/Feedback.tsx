/**
 * 失败反馈说明部件
 *
 * 失败写在出错的地方，按回包 code 给出人话说明。
 * 回包没有 code 或 code 不认识时，原样显示 error 的文字。
 * 不变式：没有类型断言（as const 除外）。部件不引用画面。没有任何成功提示条。
 */

import { formatErrorMessage } from './messages';
import styles from './Feedback.module.css';

export interface FeedbackProps {
  error?: unknown;
  code?: string | null;
  message?: string | null;
  className?: string;
  onRetry?: () => void;
  'data-testid'?: string;
}

export function Feedback({
  error,
  code,
  message,
  className,
  onRetry,
  'data-testid': testId = 'feedback-error',
}: FeedbackProps) {
  if (!error && !message && !code) {
    return null;
  }

  const text = message ?? formatErrorMessage(error, code);

  let containerClass = styles.container;
  if (className) {
    containerClass = `${styles.container} ${className}`;
  }

  return (
    <div className={containerClass} data-testid={testId} role="alert">
      <span className={styles.mark} aria-hidden="true">
        ▲
      </span>
      <span className={styles.text}>{text}</span>
      {onRetry && (
        <button
          type="button"
          onClick={onRetry}
          className={styles.retryBtn}
          data-testid="feedback-retry-button"
        >
          重试
        </button>
      )}
    </div>
  );
}

export default Feedback;
