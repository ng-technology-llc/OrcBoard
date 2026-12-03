import { defineAction, type ActionDefinition } from '../define/define';

export interface DeviceInfo {
  remote?: boolean;
  isRemote?: boolean;
  readonly?: boolean;
  isReadonly?: boolean;
  offline?: boolean;
  isOffline?: boolean;
  [key: string]: unknown;
}

declare module '../define/define' {
  interface ActionDefinition<TParams = unknown, TResult = unknown> {
    id?: string;
    canRun?: (device?: DeviceInfo | null) => boolean;
  }
}

export interface ActionConfig<TParams, TResult> {
  id: string;
  endpoint: string;
  localOnly?: boolean;
  sends?: boolean;
  hasSideEffect?: boolean;
  canRun?: (device?: DeviceInfo | null) => boolean;
  run: (params: TParams) => Promise<TResult>;
}

export function makeAction<TParams = unknown, TResult = unknown>(
  config: ActionConfig<TParams, TResult>,
): ActionDefinition<TParams, TResult> {
  const defaultCanRun = (device?: DeviceInfo | null): boolean => {
    if (!device) return true;
    if (device.readonly || device.isReadonly) return false;
    if (config.localOnly && (device.remote || device.isRemote)) return false;
    return true;
  };

  return defineAction<TParams, TResult>({
    id: config.id,
    name: config.id,
    endpoint: config.endpoint,
    localOnly: config.localOnly,
    sends: config.sends,
    hasSideEffect: config.hasSideEffect,
    canRun: config.canRun ?? defaultCanRun,
    run: config.run,
  });
}
