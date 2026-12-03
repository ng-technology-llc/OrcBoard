/**
 * 领队模型菜单的展开部分：按渠道分组（Claude / agy / Codex），当前模型加粗并获得初始焦点。
 * Esc 关闭并把焦点还给触发按钮；选中后向 /api/models 提交 brief 用途的模型。
 * 只在点开「更换模型」后才用到，由 ModelPicker 按需下载（#1438），不在工作台首屏 chunk 里。
 */

import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import type { UseQueryResult } from '@tanstack/react-query';
import { useUpdateModels } from '../../../api/endpoints/models';
import type { ApiModels, ModelInfo } from '../../../api/gen/endpoints/models';
import { ModelName } from '../../../parts/tags';
import { Text } from '../../../parts/Text';
import './model-menu.css';

export interface ModelMenuProps {
  /** 模型清单：由触发按钮那一层读（点开才读，见 ModelPicker），菜单只管显示 */
  models: UseQueryResult<ApiModels, Error>;
  /** 当前生效的模型名（用于加粗对应项） */
  currentName: string | null;
  /** 收起菜单；restoreFocus 时把焦点还给触发按钮 */
  close: (restoreFocus: boolean) => void;
  /** 选中之后的回调（焦点已先还给触发按钮） */
  onChosen?: () => void;
}

/** 渠道名：claude → Claude，agy 与 codex 按原样大写首字母。 */
export function providerGroupName(provider: string): string {
  if (provider === 'claude') return 'Claude';
  if (provider === 'agy') return 'agy';
  if (provider === 'codex') return 'Codex';
  return provider === '' ? 'other' : provider.charAt(0).toUpperCase() + provider.slice(1);
}

/** 按渠道分组，保持后台给的顺序。 */
export function groupModels(available: ModelInfo[]): { group: string; items: ModelInfo[] }[] {
  const order: string[] = [];
  const map = new Map<string, ModelInfo[]>();
  for (const m of available) {
    const group = providerGroupName(m.provider || 'other');
    const list = map.get(group);
    if (list) {
      list.push(m);
    } else {
      order.push(group);
      map.set(group, [m]);
    }
  }
  return order.map((group) => ({ group, items: map.get(group) ?? [] }));
}

export default function ModelMenu({ models, currentName, close, onChosen }: ModelMenuProps) {
  const menuRef = useRef<HTMLDivElement | null>(null);
  const update = useUpdateModels();
  const [failure, setFailure] = useState<string | null>(null);

  const available: ModelInfo[] = models.data?.available ?? [];
  const briefModelId = models.data?.jobs.brief.model ?? null;
  const groups = groupModels(available);

  useEffect(() => {
    const current = menuRef.current?.querySelector<HTMLButtonElement>('[data-current="1"]');
    const first = menuRef.current?.querySelector<HTMLButtonElement>('[role="menuitem"]');
    (current ?? first)?.focus();
  }, [models.data]);

  async function choose(item: ModelInfo) {
    setFailure(null);
    try {
      await update.mutateAsync({ job: 'brief', model: item.id });
      close(true);
      onChosen?.();
    } catch (err) {
      setFailure(err instanceof Error ? `换模型失败：${err.message}` : '换模型失败');
    }
  }

  function onMenuKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      close(true);
      return;
    }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const items = Array.from(menuRef.current?.querySelectorAll<HTMLButtonElement>('[role="menuitem"]') ?? []);
      if (items.length === 0) return;
      const at = items.findIndex((el) => el === document.activeElement);
      const next = e.key === 'ArrowDown' ? (at + 1) % items.length : (at - 1 + items.length) % items.length;
      items[next]?.focus();
    }
  }

  return (
    <div ref={menuRef} role="menu" aria-label="领队的模型" className="wb-model-menu" onKeyDown={onMenuKeyDown}>
      {models.isLoading ? <p className="wb-model-note">正在读取模型…</p> : null}
      {models.error ? <p className="wb-model-note">无法读取模型列表</p> : null}
      {groups.map(({ group, items }) => (
        <div key={group} className="wb-model-group" role="group" aria-label={group}>
          <div className="wb-model-group-label">{group}</div>
          {items.map((item) => {
            const isCurrent =
              (briefModelId !== null && item.id === briefModelId) ||
              (currentName !== null && item.name === currentName);
            return (
              <button
                key={item.id}
                type="button"
                role="menuitem"
                className={isCurrent ? 'wb-model-item is-current' : 'wb-model-item'}
                data-current={isCurrent ? '1' : '0'}
                aria-current={isCurrent ? 'true' : undefined}
                disabled={update.isPending}
                onClick={() => void choose(item)}
              >
                {isCurrent ? (
                  <b>
                    <Text>{item.name}</Text>
                  </b>
                ) : (
                  <ModelName model={item.name} showCross={false} />
                )}
              </button>
            );
          })}
        </div>
      ))}
      {failure ? (
        <p className="wb-model-note wb-model-failure" role="alert">
          <Text>{failure}</Text>
        </p>
      ) : null}
    </div>
  );
}
