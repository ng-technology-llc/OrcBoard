/**
 * 「角色与模型」页底的应用栏（#2676）：有改动才出现，贴在页底；手机上在底部导航之上。
 * 不变式：没有类型断言（as const 除外）。
 */

import { Text } from '../../parts/Text';

export function ApplyBar(props: {
  count: number;
  applying: boolean;
  locked: boolean;
  error: string;
  onDiscard: () => void;
  onApply: () => void;
}) {
  const { count, applying, locked, error, onDiscard, onApply } = props;
  if (count === 0) return null;
  return (
    <div className="roles-apply" data-testid="roles-apply-bar">
      <div className="roles-apply__text">
        <Text>{`改了 ${count} 处，下一项起生效`}</Text>
        {error && (
          <p className="roles-apply__error" role="alert">
            <Text>{`没有应用：${error}`}</Text>
          </p>
        )}
      </div>
      <div className="roles-apply__actions">
        <button type="button" className="roles-btn" disabled={applying} onClick={onDiscard}>
          放弃改动
        </button>
        <button type="button" className="roles-btn roles-btn--primary" disabled={applying || locked} onClick={onApply}>
          {applying ? '正在应用…' : '应用'}
        </button>
      </div>
    </div>
  );
}
