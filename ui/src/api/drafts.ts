import { STORAGE_KEYS, readStorage, writeStorage, removeStorage } from './storage';

export interface PaneDraftData {
  text: string;
  quote?: string;
}

type DraftListener = (pane: string, text: string) => void;

function isObject(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

function parseDraftStore(raw: string | null): Record<string, PaneDraftData> {
  if (!raw) return {};
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isObject(parsed)) return {};

    const result: Record<string, PaneDraftData> = {};
    for (const [pane, val] of Object.entries(parsed)) {
      if (typeof val === 'string') {
        result[pane] = { text: val };
      } else if (isObject(val)) {
        const text = typeof val.text === 'string' ? val.text : '';
        const quote = typeof val.quote === 'string' ? val.quote : undefined;
        result[pane] = { text, ...(quote ? { quote } : {}) };
      }
    }
    return result;
  } catch {
    return {};
  }
}

function persistDraftStore(data: Record<string, PaneDraftData>): void {
  const clean: Record<string, PaneDraftData> = {};
  for (const [pane, item] of Object.entries(data)) {
    if (item.text.trim() || (item.quote && item.quote.trim())) {
      clean[pane] = item;
    }
  }

  if (Object.keys(clean).length === 0) {
    removeStorage(STORAGE_KEYS.LEAD_COMPOSE);
  } else {
    writeStorage(STORAGE_KEYS.LEAD_COMPOSE, JSON.stringify(clean));
  }
}

let composing = false;
let pendingAppends: Record<string, string> = {};
const listeners = new Set<DraftListener>();

function notify(pane: string, text: string): void {
  for (const listener of listeners) {
    try {
      listener(pane, text);
    } catch {
      // 避免监听器报错影响主流程
    }
  }
}

function flushPending(): void {
  const currentPending = pendingAppends;
  pendingAppends = {};

  const entries = Object.entries(currentPending);
  if (entries.length === 0) return;

  const store = parseDraftStore(readStorage(STORAGE_KEYS.LEAD_COMPOSE));
  for (const [pane, extra] of entries) {
    if (!extra) continue;
    const existing = store[pane]?.text ?? '';
    const updated = existing ? `${existing}${extra}` : extra;
    const quote = store[pane]?.quote;
    store[pane] = { text: updated, ...(quote ? { quote } : {}) };
    notify(pane, updated);
  }
  persistDraftStore(store);
}

function handleCompositionStart(): void {
  composing = true;
}

function handleCompositionEnd(): void {
  composing = false;
  flushPending();
}

if (typeof window !== 'undefined') {
  window.addEventListener('compositionstart', handleCompositionStart, true);
  window.addEventListener('compositionend', handleCompositionEnd, true);
}

export function isComposing(): boolean {
  return composing;
}

export function setComposingForTesting(val: boolean): void {
  composing = val;
  if (!val) {
    flushPending();
  }
}

export function getDraft(pane: string): string {
  if (!pane) return '';
  const store = parseDraftStore(readStorage(STORAGE_KEYS.LEAD_COMPOSE));
  return store[pane]?.text ?? '';
}

export function setDraft(pane: string, text: string): void {
  if (!pane) return;
  const store = parseDraftStore(readStorage(STORAGE_KEYS.LEAD_COMPOSE));
  const quote = store[pane]?.quote;
  store[pane] = { text, ...(quote ? { quote } : {}) };
  persistDraftStore(store);
  notify(pane, text);
}

export function getQuote(pane: string): string {
  if (!pane) return '';
  const store = parseDraftStore(readStorage(STORAGE_KEYS.LEAD_COMPOSE));
  return store[pane]?.quote ?? '';
}

export function setQuote(pane: string, quote: string): void {
  if (!pane) return;
  const store = parseDraftStore(readStorage(STORAGE_KEYS.LEAD_COMPOSE));
  const text = store[pane]?.text ?? '';
  store[pane] = { text, quote };
  persistDraftStore(store);
}

export function clearDraft(pane: string): void {
  if (!pane) return;
  const store = parseDraftStore(readStorage(STORAGE_KEYS.LEAD_COMPOSE));
  delete store[pane];
  persistDraftStore(store);
  notify(pane, '');
}

export function appendDraft(pane: string, text: string): void {
  if (!pane || !text) return;

  if (composing) {
    const existing = pendingAppends[pane] ?? '';
    pendingAppends[pane] = `${existing}${text}`;
    return;
  }

  const current = getDraft(pane);
  const updated = current ? `${current}${text}` : text;
  setDraft(pane, updated);
}

export function subscribeDrafts(listener: DraftListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function subscribeDraft(pane: string, listener: (text: string) => void): () => void {
  return subscribeDrafts((targetPane, text) => {
    if (targetPane === pane) {
      listener(text);
    }
  });
}
