/**
 * 模型显示名（#1666，原 #1553）：全站同一个模型只有一种写法。
 *
 * 后台给到页面的模型名有两种来源：
 * - 已经是显示名：终端状态行读到的（「Opus 5.5」「DeepSeek V4.1 Flash」）、/api/models 的 name
 *   （「Haiku 5.5」「Gemini 3.8 Flash (High)」「GPT-5」）。有大写或空格的一律原样返回。
 * - 原名：领队技能角色表、命令行参数里的写法（claude-opus-5-5、gemini-3.8-flash-high、deepseek-v4.1-flash）。
 *   认得出家族的按同一套规则换成显示名，写法与后台 infer._format_claude_model_key、终端状态行一致；
 *   结尾的 high / medium / low 写成「(High)」，同 Gemini 的显示名。
 * 认不出家族的原名原样返回（例如自定义直连模型 fast-tidy-1），不猜。
 * 家族色彩档位仍由 model/families 的 modelTone 判断，本文件只管字。
 */

const CLAUDE_TIERS = new Set(['opus', 'sonnet', 'haiku', 'fable']);
const SUFFIX_TIERS = new Set(['high', 'medium', 'low']);

function title(word: string): string {
  return word === '' ? word : word.charAt(0).toUpperCase() + word.slice(1);
}

function isNumber(word: string): boolean {
  return /^\d+(?:\.\d+)*$/.test(word);
}

/** claude-opus-5-5 → Opus 5.5；claude-3-5-haiku → Haiku 3.5；opus → Opus */
function claudeName(words: readonly string[]): string | null {
  const tier = words.find((w) => CLAUDE_TIERS.has(w));
  if (!tier) return null;
  const rest = words.filter((w) => w !== tier);
  if (!rest.every(isNumber)) return null;
  return rest.length > 0 ? `${title(tier)} ${rest.join('.')}` : title(tier);
}

/** 版本号原样（3.8、v4.1 → V4.1），其余词首字母大写，用空格连 */
function words(list: readonly string[]): string {
  return list.map((w) => (isNumber(w) ? w : title(w))).join(' ');
}

function familyName(parts: readonly string[]): string | null {
  const [head, ...rest] = parts;
  if (head === undefined) return null;
  if (head === 'claude') return claudeName(rest);
  if (CLAUDE_TIERS.has(head)) return claudeName(parts);
  if (head === 'gemini') return rest.length > 0 ? `Gemini ${words(rest)}` : 'Gemini';
  if (head === 'deepseek') return rest.length > 0 ? `DeepSeek ${words(rest)}` : 'DeepSeek';
  if (head === 'grok') return rest.length > 0 ? `Grok ${words(rest)}` : 'Grok';
  if (head === 'gpt') {
    const [version, ...more] = rest;
    if (version === undefined) return 'GPT';
    return more.length > 0 ? `GPT-${version} ${words(more)}` : `GPT-${version}`;
  }
  return null;
}

/** 模型的显示名：空值给空串；已是显示名的原样；认得出的原名换成显示名；其余原样。 */
export function modelLabel(raw: string | null | undefined): string {
  const text = (raw ?? '').trim();
  if (text === '') return '';
  if (/[A-Z\s]/.test(text)) return text;
  const parts = text.split('-').filter((p) => p !== '');
  let suffix = '';
  const last = parts[parts.length - 1];
  if (parts.length > 1 && last !== undefined && SUFFIX_TIERS.has(last)) {
    parts.pop();
    suffix = ` (${title(last)})`;
  }
  const name = familyName(parts);
  return name === null ? text : `${name}${suffix}`;
}
