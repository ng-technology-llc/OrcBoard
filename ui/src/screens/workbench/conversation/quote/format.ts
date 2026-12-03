/**
 * 引用与图片标记的文字格式：发出去的话怎么带引用、从记录里怎么把引用读回来、粘贴图片的 [图片：路径] 标记。
 * 纯函数，不碰 DOM。不变式：没有类型断言（as const 除外）。
 */

// ---------- 引用 ----------

/** 引用超过这个字数只留开头，以「…」结尾 */
export const QUOTE_MAX = 300;

export function clipQuote(text: string, max: number = QUOTE_MAX): string {
  const chars = Array.from(
    text
      .replace(/\r\n?/g, '\n')
      .replace(/[ \t]+/g, ' ')
      .replace(/\n{2,}/g, '\n')
      .trim(),
  );
  return chars.length > max ? `${chars.slice(0, max - 1).join('').trimEnd()}…` : chars.join('');
}

const quoteLines = (quote: string): string[] =>
  quote
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean);

/** 发给领队的话：「> 引用」逐行，空一行，再接正文 */
export function quotedBody(quote: string, words: string): string {
  const lines = quoteLines(quote);
  return lines.length > 0 ? `${lines.map((line) => `> ${line}`).join('\n')}\n\n${words}` : words;
}

export interface QuoteSegment {
  quote: string;
  words: string;
}

/** 把发出去的一条话拆成「引用 + 正文」若干段；没有引用的话就是一段只有正文的 */
export function quoteSegments(raw: string): QuoteSegment[] {
  const lines = raw.replace(/\r\n?/g, '\n').replace(/^\n+/, '').split('\n');
  const parts: { quote: string; words: string[] }[] = [];
  let cur: { quote: string; words: string[] } = { quote: '', words: [] };
  for (let i = 0; i < lines.length; ) {
    const line = lines[i] ?? '';
    const prev = i === 0 ? '' : (lines[i - 1] ?? '');
    if (line.startsWith('>') && (i === 0 || !prev.trim())) {
      let j = i;
      while (j < lines.length && (lines[j] ?? '').startsWith('>')) j++;
      if (j < lines.length && !(lines[j] ?? '').trim() && lines.slice(j).some((l) => l.trim())) {
        if (cur.quote || cur.words.some((l) => l.trim())) parts.push(cur);
        cur = {
          quote: lines
            .slice(i, j)
            .map((l) => l.replace(/^>\s?/, ''))
            .join('\n')
            .trim(),
          words: [],
        };
        i = j + 1;
        continue;
      }
    }
    cur.words.push(line);
    i++;
  }
  parts.push(cur);
  return parts.map((p) => ({ quote: p.quote, words: p.words.join('\n').trim() }));
}

/** 整条领队消息当作引用时的文字：读者看到的字，去掉 Markdown 记号 */
export function quotePlain(md: string): string {
  return md
    .replace(/\r\n?/g, '\n')
    .replace(/^\s*(```|~~~).*$/gm, '')
    .split('\n')
    .map((line) =>
      line
        .replace(/^\s{0,3}#{1,6}\s+/, '')
        .replace(/^\s*>\s?/, '')
        .replace(/^\s*[-*+]\s+/, '')
        .replace(/^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/, '')
        .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
        .replace(/\*\*|__|~~|`/g, '')
        .replace(/\s*\|\s*/g, ' ')
        .trim(),
    )
    .filter(Boolean)
    .join('\n');
}

// ---------- 图片标记 ----------

const IMAGE_MARK_SOURCE = '\\[图片：[^\\]]+\\]';
/** 老记录里的图片是缓存目录下的文件路径 */
const PASTE_PATH_SOURCE = '\\S*pastes/\\S+\\.(?:png|jpe?g|gif|webp)';

export function imageMarks(text: string): string[] {
  return text.match(new RegExp(IMAGE_MARK_SOURCE, 'g')) ?? [];
}

const tidyLines = (text: string): string =>
  text
    .split('\n')
    .map((line) => line.replace(/[ \t]{2,}/g, ' ').trim())
    .join('\n')
    .replace(/\n{3,}/g, '\n\n')
    .trim();

/** 把图片标记拿出来：words 是剩下的话，marks 是标记原样 */
export function splitImageMarks(text: string): { words: string; marks: string[] } {
  const marks = imageMarks(text);
  if (marks.length === 0) return { words: text, marks };
  return { words: tidyLines(text.replace(new RegExp(IMAGE_MARK_SOURCE, 'g'), ' ')), marks };
}

export function joinImageMarks(words: string, marks: readonly string[]): string {
  return [words, ...marks].join('\n');
}

export interface ShownWords {
  /** 「图片」或「图片 ×N」，没有图片是空串 */
  image: string;
  body: string;
}

/** 显示用：图片路径或标记换成一个计数标签，正文去掉它们 */
export function shownWords(text: string, images = 0): ShownWords {
  const marks = imageMarks(text).length;
  const paths = (text.match(new RegExp(PASTE_PATH_SOURCE, 'g')) ?? []).length;
  const count = Math.max(marks, paths, marks === 0 && paths === 0 ? images : 0);
  const body = tidyLines(
    text.replace(new RegExp(IMAGE_MARK_SOURCE, 'g'), ' ').replace(new RegExp(PASTE_PATH_SOURCE, 'g'), ' '),
  );
  return { image: count > 0 ? `图片${count > 1 ? ` ×${count}` : ''}` : '', body };
}

/** 把一段话里每个粘进来的标记之间用一个空格连起来插入 */
export function insertAt(value: string, pos: number, insert: string): { value: string; caret: number } {
  const at = Math.max(0, Math.min(pos, value.length));
  const next = `${value.slice(0, at)}${insert}${value.slice(at)}`;
  return { value: next, caret: at + insert.length };
}
