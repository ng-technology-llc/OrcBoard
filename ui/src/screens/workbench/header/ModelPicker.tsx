/**
 * 领队模型菜单的触发按钮；点开后的菜单在 ModelMenu，按需下载（#1438），不在工作台首屏 chunk 里。
 */

import { useRef, useState } from 'react';
import { useModels } from '../../../api/endpoints/models';
import { lazyPart } from '../lazy-part';

const ModelMenu = lazyPart(() => import('./ModelMenu'));

export interface ModelPickerProps {
  /** 触发按钮的文字 */
  triggerLabel: string;
  /** 当前生效的模型名（用于加粗对应项） */
  currentName: string | null;
  /** 触发按钮的附加类名 */
  triggerClassName?: string;
  /** 选中之后的回调（焦点已先还给触发按钮） */
  onChosen?: () => void;
  /** 断线时停用触发按钮 */
  disabled?: boolean;
}

export function ModelPicker({
  triggerLabel,
  currentName,
  triggerClassName,
  onChosen,
  disabled = false,
}: ModelPickerProps) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  // 清单在这一层读、点开才读（同拆分前）：菜单是点开时才挂上的，读在菜单里会随挂载重读（开发模式 StrictMode 挂两次就多读一次）
  const models = useModels({ enabled: open });

  function close(restoreFocus: boolean) {
    setOpen(false);
    if (restoreFocus) triggerRef.current?.focus();
  }

  return (
    <span className="wb-model-picker">
      <button
        ref={triggerRef}
        type="button"
        className={triggerClassName ?? 'wb-link'}
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={disabled}
        onClick={() => setOpen((v) => !v)}
      >
        {triggerLabel}
      </button>
      {open ? <ModelMenu models={models} currentName={currentName} close={close} onChosen={onChosen} /> : null}
    </span>
  );
}

export default ModelPicker;
