/**
 * 版本刷新机制与草稿暂存恢复
 *
 * 规范：版本号变了就刷新；有草稿、组字中、答题撤回窗口没走完时等它们结束再刷新；
 * 刷新前把草稿按旧格式写进 sessionStorage["orcboard.uiReloadDrafts"]，刷新后读回。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import {
  readUiReloadDrafts,
  writeUiReloadDrafts,
  removeUiReloadDrafts,
  readLeadComposeStore,
  type UiReloadDraftsData,
} from './storage';
import { isComposing, setDraft } from './drafts';

let currentUiVersion: string | null = null;
let pendingUiVersion: string | null = null;
let updatePending = false;
let answerUndoActive = false;
const answerUndoGuards = new Set<string>();
let answerInputsStore: Record<string, string> = {};

type VersionListener = (pending: boolean, newVersion: string | null) => void;
const versionListeners = new Set<VersionListener>();

let reloadAction: () => void = () => {
  if (typeof window !== 'undefined' && window.location) {
    window.location.reload();
  }
};

export function setReloadActionForTesting(fn: () => void): void {
  reloadAction = fn;
}

export function getCurrentUiVersion(): string | null {
  return currentUiVersion;
}

export function getPendingUiVersion(): string | null {
  return pendingUiVersion;
}

export function isUiUpdatePending(): boolean {
  return updatePending;
}

export function setAnswerUndoActive(active: boolean): void {
  answerUndoActive = active;
  if (!active && pendingUiVersion !== null) {
    tryPendingReload();
  }
}

export function acquireAnswerUndoGuard(key: string): void {
  answerUndoGuards.add(key);
}

export function releaseAnswerUndoGuard(key: string): void {
  if (!answerUndoGuards.delete(key)) return;
  if (!isAnswerUndoActive() && pendingUiVersion !== null) {
    tryPendingReload();
  }
}

export function isAnswerUndoActive(): boolean {
  return answerUndoActive || answerUndoGuards.size > 0;
}

export function setAnswerInput(key: string, value: string): void {
  if (value.trim()) {
    answerInputsStore[key] = value;
  } else {
    delete answerInputsStore[key];
  }
}

export function clearAnswerInputs(): void {
  answerInputsStore = {};
  if (pendingUiVersion !== null) {
    tryPendingReload();
  }
}

export function getAnswerInputs(): Record<string, string> {
  return { ...answerInputsStore };
}

export function hasUnsentDrafts(): boolean {
  const store = readLeadComposeStore();
  for (const item of Object.values(store)) {
    if (item.text.trim()) return true;
  }
  for (const val of Object.values(answerInputsStore)) {
    if (val.trim()) return true;
  }
  if (typeof document !== 'undefined') {
    const fields = document.querySelectorAll('textarea, input[type="text"], [data-answer-input]');
    for (const el of fields) {
      if ('value' in el && typeof el.value === 'string' && el.value.trim().length > 0) {
        return true;
      }
    }
  }
  return false;
}

export function isReloadBlocked(): boolean {
  return isComposing() || hasUnsentDrafts() || isAnswerUndoActive();
}

export function stashReloadDrafts(): void {
  const draft: Record<string, string> = {};
  const store = readLeadComposeStore();
  for (const [pane, item] of Object.entries(store)) {
    if (item.text.trim()) draft[pane] = item.text;
  }
  const answerInputs: Record<string, string> = {};
  for (const [k, v] of Object.entries(answerInputsStore)) {
    if (v.trim()) answerInputs[k] = v;
  }
  if (typeof document !== 'undefined') {
    const composeFields = document.querySelectorAll('#compose, #lead-compose');
    for (const el of composeFields) {
      if ('value' in el && typeof el.value === 'string' && el.value.trim().length > 0) {
        const pane = el.getAttribute('data-pane') || 'default';
        draft[pane] = el.value;
      }
    }
    const answerFields = document.querySelectorAll('[data-answer-input]');
    for (const el of answerFields) {
      if ('value' in el && typeof el.value === 'string' && el.value.trim().length > 0) {
        const key = el.getAttribute('data-answer-key') || 'answer';
        answerInputs[key] = el.value;
      }
    }
  }
  writeUiReloadDrafts({ draft, answerInputs });
}

export function restoreReloadDrafts(): UiReloadDraftsData | null {
  const saved = readUiReloadDrafts();
  if (!saved) return null;
  for (const [pane, text] of Object.entries(saved.draft)) {
    if (text) setDraft(pane, text);
  }
  for (const [k, text] of Object.entries(saved.answerInputs)) {
    if (text) setAnswerInput(k, text);
  }
  removeUiReloadDrafts();
  return saved;
}

function notifyListeners(): void {
  for (const listener of versionListeners) {
    try {
      listener(updatePending, pendingUiVersion);
    } catch { /* 避免影响主流程 */ }
  }
}

export function subscribeVersionUpdates(listener: VersionListener): () => void {
  versionListeners.add(listener);
  return () => {
    versionListeners.delete(listener);
  };
}

function executeReload(targetVersion?: string): void {
  stashReloadDrafts();
  if (targetVersion) {
    currentUiVersion = targetVersion;
  }
  pendingUiVersion = null;
  updatePending = false;
  notifyListeners();
  reloadAction();
}

export function tryPendingReload(): boolean {
  if (pendingUiVersion === null) return false;
  if (isReloadBlocked()) return false;
  const target = pendingUiVersion;
  executeReload(target);
  return true;
}

export function handleUiVersion(version: string | number | undefined): void {
  if (version === undefined || version === null || version === '') return;
  const strVersion = String(version);
  if (currentUiVersion === null) {
    currentUiVersion = strVersion;
    return;
  }
  if (currentUiVersion === strVersion) return;

  if (isReloadBlocked()) {
    pendingUiVersion = strVersion;
    if (!updatePending) {
      updatePending = true;
      notifyListeners();
    }
    return;
  }

  executeReload(strVersion);
}

export function triggerManualReload(): void {
  executeReload(pendingUiVersion ?? undefined);
}

export function resetVersionForTesting(): void {
  currentUiVersion = null;
  pendingUiVersion = null;
  updatePending = false;
  answerUndoActive = false;
  answerUndoGuards.clear();
  answerInputsStore = {};
  versionListeners.clear();
}

if (typeof window !== 'undefined') {
  window.addEventListener('compositionend', () => {
    setTimeout(() => {
      if (pendingUiVersion !== null) tryPendingReload();
    }, 0);
  });
}
