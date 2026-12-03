// A thin space between hanzi and Latin letters or digits, applied to rendered text (never inside code, pre or attributes).
const CJK = '⺀-⻿぀-ヿ㐀-䶿一-鿿豈-﫿';
const reCJK = new RegExp(`[${CJK}]$`);
const reCL = new RegExp(`([${CJK}])([A-Za-z0-9#])`, 'g');
const reLC = new RegExp(`([A-Za-z0-9%#])([${CJK}])`, 'g');
const reDate = /(?:\d{4}年)?\d{1,2}月\d{1,2}日/g;
const reLeadLatin = /^[A-Za-z0-9#]/;

function spacePlain(str: string): string {
  return str.replace(reCL, '$1\u2009$2').replace(reLC, '$1\u2009$2');
}

/**
 * 在汉字与西文字符／数字／特定符号之间插入薄空格 (\u2009)
 * 规则与旧版 static/js/core.js spaceText 一致，但完整日期「(YYYY年)?M月D日」内部不插空格
 */
export function spaceText(text: string | null | undefined): string {
  if (text == null) return '';
  const str = String(text);
  reDate.lastIndex = 0;
  let out = '';
  let pos = 0;
  let prevWasDate = false;
  let match = reDate.exec(str);
  while (match !== null) {
    const start = match.index;
    const prevCh = start > 0 ? str[start - 1] : '';
    if (prevCh !== undefined && prevCh >= '0' && prevCh <= '9') {
      match = reDate.exec(str);
      continue;
    }
    const seg = spacePlain(str.slice(pos, start));
    if (prevWasDate && seg && reLeadLatin.test(seg)) out += '\u2009';
    out += seg;
    if (out && reCJK.test(out)) out += '\u2009';
    out += match[0];
    pos = start + match[0].length;
    prevWasDate = true;
    match = reDate.exec(str);
  }
  const tail = spacePlain(str.slice(pos));
  if (prevWasDate && tail && reLeadLatin.test(tail)) out += '\u2009';
  return out + tail;
}
