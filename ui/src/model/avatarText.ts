/**
 * 领队圆头像里的字：领队列表、左栏、宽屏页头、手机页头四处共用这一个函数（#1761），
 * 同一位领队在哪儿看到的头像字都一样。规则照领队列表样稿 A 定的（#1653）：
 * 名字按「-」「_」「.」、空格分成几段，有两段以上取前两段的头一个字（orcboard → ab），
 * 只有一段取前两个字（ops → op）；汉字名只取第一个字。英文字母一律小写。没有名字时返回空串。
 */
export function avatarText(name: string): string {
  const parts = name.trim().split(/[-_.\s]+/u).filter((p) => p !== '');
  const first = parts[0];
  if (first === undefined) return '';
  const head = Array.from(first);
  if (/\p{Script=Han}/u.test(head[0] ?? '')) return head[0] ?? '';
  const second = parts[1];
  const text = second === undefined ? head.slice(0, 2).join('') : `${head[0] ?? ''}${Array.from(second)[0] ?? ''}`;
  return text.toLowerCase();
}
