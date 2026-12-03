import { createElement } from 'react';
import type { ReactElement } from 'react';
import type { CardDefinition } from '../define/define';

const cardModules: Record<string, unknown> = import.meta.glob('../cards/*/index.{ts,tsx}', {
  eager: true,
});

function isObject(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

function isCardDefinition(val: unknown): val is CardDefinition {
  if (!isObject(val)) return false;
  return typeof val.kind === 'string' && typeof val.component === 'function';
}

function extractCard(mod: unknown): CardDefinition | null {
  if (isCardDefinition(mod)) {
    return mod;
  }
  if (isObject(mod) && isCardDefinition(mod.default)) {
    return mod.default;
  }
  return null;
}

export function collectCards(
  modules: Record<string, unknown> = cardModules,
): Map<string, CardDefinition> {
  const map = new Map<string, CardDefinition>();
  const paths = Object.keys(modules).sort();
  for (const path of paths) {
    const card = extractCard(modules[path]);
    if (card) {
      map.set(card.kind, card);
    }
  }
  return map;
}

const registeredCards = collectCards();

export interface CardProps {
  kind: string;
  [key: string]: unknown;
}

export function Card({ kind, ...restProps }: CardProps): ReactElement {
  const definition = registeredCards.get(kind);
  if (!definition) {
    return createElement('div', null, `不支持的卡片：${kind}`);
  }
  const Component = definition.component;
  return createElement(Component, { kind, ...restProps });
}

export function getRegisteredCards(): Map<string, CardDefinition> {
  return registeredCards;
}

// 附加种类：一个目录的 index 除默认导出外，可再导出 extraCards（卡片定义的数组），一并登记。
function collectExtraCards(modules: Record<string, unknown>): CardDefinition[] {
  const extra: CardDefinition[] = [];
  for (const path of Object.keys(modules).sort()) {
    const mod = modules[path];
    if (!isObject(mod) || !Array.isArray(mod.extraCards)) continue;
    for (const item of mod.extraCards) {
      if (isCardDefinition(item)) extra.push(item);
    }
  }
  return extra;
}

for (const card of collectExtraCards(cardModules)) {
  registeredCards.set(card.kind, card);
}
