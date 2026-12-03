/**
 * 版本更新提示条（B-shell-304、B-shell-305、B-shell-306）
 *
 * 看板通知有新版本，但手上还有没发的话（`hasUnsentDrafts`）：不自动重载，
 * 在内容区顶部出一条提示，点「刷新页面」由用户决定什么时候重载（`triggerManualReload`）。
 * 重载前草稿按旧格式暂存，重载后由 `restoreReloadDrafts` 放回输入框；
 * 之后轮询回的还是同一个版本，`handleUiVersion` 认得，不再重载、提示条不再出现。
 *
 * 样子是吸顶的圆角浮条（`shell.css` 的 `.update-notice`，#1636）。
 * 文字按 `docs/design/copy.md` 写：说明「看板有新版本」，按钮「刷新页面」。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useEffect, useState } from 'react';
import { isUiUpdatePending, subscribeVersionUpdates, triggerManualReload } from '../api/version';

export function UpdateNotice() {
  const [pending, setPending] = useState<boolean>(() => isUiUpdatePending());

  useEffect(() => {
    return subscribeVersionUpdates((isPending) => {
      setPending(isPending);
    });
  }, []);

  if (!pending) return null;

  return (
    <div data-update-notice="true" aria-live="polite" className="update-notice">
      <span>看板有新版本</span>
      <button
        type="button"
        className="update-notice__btn"
        onClick={() => {
          triggerManualReload();
        }}
      >
        刷新页面
      </button>
    </div>
  );
}

export default UpdateNotice;
