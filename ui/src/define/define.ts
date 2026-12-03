import type { ComponentType } from 'react';
import type { ScreenId, OverlayId } from './ids';

export interface ScreenMatchResult {
  matched: boolean;
  params?: Record<string, string>;
}

export type ScreenMatchFn = (path: string) => boolean | ScreenMatchResult | null | undefined;

export interface ScreenMatchRule {
  test: ScreenMatchFn;
  priority?: number;
  isFallback?: boolean;
}

export type ScreenMatch = ScreenMatchFn | ScreenMatchRule;

export interface ScreenDefinition<TId extends ScreenId = ScreenId> {
  id: TId;
  match: ScreenMatch;
  resolve?: (board?: unknown) => unknown;
  title: string | ((params?: Record<string, string>) => string);
  nav?: boolean | { label?: string; icon?: string; order?: number };
  aside?: ComponentType;
  examples: readonly string[] | string[];
  component: ComponentType;
}

export function defineFallbackMatch(test: ScreenMatchFn): ScreenMatchRule {
  return {
    test,
    priority: -1000,
    isFallback: true,
  };
}

export function defineScreen<TId extends ScreenId>(definition: ScreenDefinition<TId>): ScreenDefinition<TId> {
  return Object.freeze({ ...definition });
}

export interface OverlayDefinition<TId extends OverlayId = OverlayId> {
  id: TId;
  open: 'route' | 'command';
  component: ComponentType;
}

export function defineOverlay<TId extends OverlayId>(definition: OverlayDefinition<TId>): OverlayDefinition<TId> {
  return Object.freeze({ ...definition });
}

export interface CardDefinition<TKind extends string = string> {
  kind: TKind;
  component: ComponentType<{ kind: TKind; [key: string]: unknown }>;
}

export function defineCard<TKind extends string>(definition: CardDefinition<TKind>): CardDefinition<TKind> {
  return Object.freeze({ ...definition });
}

export interface ActionContext {
  isReadonly?: boolean;
  isRemote?: boolean;
  isOffline?: boolean;
}

export interface ActionDefinition<TParams = unknown, TResult = unknown> {
  name: string;
  endpoint: string;
  localOnly?: boolean;
  sends?: boolean;
  hasSideEffect?: boolean;
  can?: (context: ActionContext) => boolean;
  run?: (params: TParams) => Promise<TResult>;
}

export function defineAction<TParams = unknown, TResult = unknown>(
  definition: ActionDefinition<TParams, TResult>,
): ActionDefinition<TParams, TResult> {
  const defaultCan = (context: ActionContext): boolean => {
    if (context.isReadonly) return false;
    if (definition.localOnly && context.isRemote) return false;
    if (definition.sends && context.isOffline) return false;
    return true;
  };

  return Object.freeze({
    ...definition,
    can: definition.can ?? defaultCan,
  });
}

export interface OpenOverlayPayload<TId extends OverlayId = OverlayId> {
  overlay: TId;
  params?: Record<string, unknown>;
}

export function openOverlay<TId extends OverlayId>(
  id: TId,
  params?: Record<string, unknown>,
): OpenOverlayPayload<TId> {
  return {
    overlay: id,
    ...(params ? { params } : {}),
  };
}
