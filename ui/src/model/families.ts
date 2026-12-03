export type ModelFamily = 'claude' | 'gemini' | 'codex' | 'cursor';
export type ModelTier = 'opus' | 'sonnet' | 'fable' | 'haiku' | 'high' | 'low' | 'deepseek' | 'default';

export interface ModelTone {
  family: ModelFamily;
  tier: ModelTier;
}

export interface ModelRowLike {
  model?: string | null;
  id?: string | null;
  harness?: string | null;
  provider?: string | null;
  kind?: string | null;
  cross?: boolean | null;
}

const MODEL_TONE_RULES: readonly [RegExp, ModelFamily, ModelTier][] = [
  [/\bdeepseek\b/i, 'codex', 'deepseek'],
  [/\bcursor\b/i, 'cursor', 'default'],
  [/gemini[^·\n]*\bhigh\b/i, 'gemini', 'high'],
  [/gemini[^·\n]*\blow\b/i, 'gemini', 'low'],
  [/\bopus\b/i, 'claude', 'opus'],
  [/\bsonnet\b/i, 'claude', 'sonnet'],
  [/\bfable\b/i, 'claude', 'fable'],
  [/\bhaiku\b/i, 'claude', 'haiku'],
  [/\b(?:gemini|agy|antigravity)\b/i, 'gemini', 'default'],
  [/\bcodex\b/i, 'codex', 'default'],
  [/\bclaude\b/i, 'claude', 'default'],
] as const;

/**
 * 判断模型名称或行对象的色彩族与档位
 * 规则与 static/js/model-label.js 一致
 */
export function modelTone(nameOrRow: string | ModelRowLike | null | undefined): ModelTone | null {
  if (nameOrRow == null) return null;
  const isObj = typeof nameOrRow === 'object';
  const row = isObj ? nameOrRow : null;

  const text = typeof nameOrRow === 'string'
    ? nameOrRow
    : [row?.model, row?.id, row?.harness, row?.provider, row?.kind]
        .filter((value): value is string => value != null && String(value).trim() !== '')
        .join(' ');

  if (!text.trim()) return null;

  // Antigravity / agy 一律算 Gemini 家族，不论它跑的是哪家模型
  if (row && (row.kind === 'agy' || row.harness === 'Antigravity')) {
    const tier: ModelTier = /\bhigh\b/i.test(text) ? 'high' : /\blow\b/i.test(text) ? 'low' : 'default';
    return { family: 'gemini', tier };
  }

  for (const [pattern, family, tier] of MODEL_TONE_RULES) {
    if (pattern.test(text)) {
      return { family, tier };
    }
  }

  return null;
}

/**
 * 获取模型所属家族
 */
export function modelFamily(nameOrRow: string | ModelRowLike | null | undefined): ModelFamily | null {
  return modelTone(nameOrRow)?.family ?? null;
}

/**
 * 格式化模型显示名（如 "Antigravity" 或 "Claude · Sonnet 3.5"）
 */
export function modelDisplayName(row: ModelRowLike | null | undefined): string {
  if (!row) return '';
  if (row.harness === 'Antigravity' || row.kind === 'agy') return 'Antigravity';
  if (row.harness && row.model) return `${row.harness} · ${row.model}`;
  return row.harness || row.model || '';
}

/**
 * 是否跨模型运行
 */
export function isCrossModel(row: ModelRowLike | null | undefined): boolean {
  return Boolean(row?.cross);
}
