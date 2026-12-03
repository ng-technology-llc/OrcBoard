/**
 * 答题卡的数据读取（纯函数，不碰界面）
 *
 * 入参是看板给的提问原样对象（board.projects[*].lead.report.asks[*]）或对话框题
 * （board.projects[*].lead.dialog）。字段读不出来时给出能显示的默认值，不抛错。
 * 不变式：没有类型断言（as const 除外）。
 */

export type Obj = Record<string, unknown>;

export function isObj(val: unknown): val is Obj {
  return typeof val === 'object' && val !== null && !Array.isArray(val);
}

function str(val: unknown): string | undefined {
  return typeof val === 'string' && val.trim() ? val : undefined;
}

function num(val: unknown): number | undefined {
  return typeof val === 'number' && Number.isFinite(val) ? val : undefined;
}

export interface AskOption {
  /** 按钮上显示的字（文件题是选项的名字） */
  label: string;
  /** 文件题选项的字母（A、B…），卡上写在名字前面；其它题没有 */
  key?: string;
  /** 点选后写进回答的字 */
  reply: string;
  /** 选项的说明：对话框题是题面那一行，文件题是 detail */
  description?: string;
}

export type AskKind = 'ask' | 'dialog';

export interface AskView {
  kind: AskKind;
  /** 稳定编号：本地暂存与撤回都按它认 */
  key: string;
  /** 发给后台的问题编号（对话框题是 tool_id） */
  askId: string;
  /** 题号，只用于发给领队的提醒文字，不在卡面显示 */
  number: string | null;
  /** 标题：后台给的 title；没有则取题面第一行 */
  title: string;
  /** 题面的第一行（问句），收起的行上在标题下面写一句 */
  question: string;
  /** 题面去掉标题、去掉「- A. …」选项行以后剩下的部分（Markdown） */
  body: string;
  /** 选项；只带一组字母的选项，说明是题面里那一行的文字 */
  options: AskOption[];
  /** 出处：领队第一次问时的原文（original_text 或 first_message），没有则 null */
  source: string | null;
  /** 任务卡的说明（explanation）；兜底卡的最后一段原文 */
  explanation: string | null;
  /** 继承下来的好处、坏处（pro、con） */
  pro: string | null;
  con: string | null;
  /** 待办任务卡（kind task）：说明写在卡上，只有「已做」 */
  isTask: boolean;
  /** 兜底卡：自动整理出来的，默认摊开领队消息的最后一段原文 */
  fallbackLast: string | null;
  /** 领队建议的原文 */
  advice: string | null;
  /** 与建议完全对应的选项下标，没有则 -1 */
  recommendedIndex: number;
  /** 已回答、等领队确认（后台的 awaiting_confirm；契约里的 answered 在真实数据里恒为 false，不按它认） */
  answered: boolean;
  /** 已回答的内容（sent_answer） */
  answeredText: string | null;
  /** 回答发出的时刻（sent_at） */
  answeredAt: string | null;
  /** 领队提出这个问题的时刻 */
  fromAt: string | null;
  /** 题回到待答，上次的回答仍记着（reasked） */
  reasked: boolean;
  /** 回到待答的原因：rewritten 领队改写了题目；lead_spoke 回复不是答案、领队之后又说了话 */
  reaskedReason: 'rewritten' | 'lead_spoke';
  previousAnswer: string | null;
  previousAnsweredAt: string | null;
  /** 选了「跳过（领队定）」、后台记着不回答（dismissed，#1768）：卡在原位写「不回答 · 恢复」 */
  dismissed: boolean;
  /** 选「不回答」的时刻（dismissed_at） */
  dismissedAt: string | null;
  /** 后台不给等待分钟数，这里恒为 null；已等待多久按 sent_at 算（waitingMinutes 函数） */
  waitingMinutes: null;
  /** 允许自行填写 */
  allowWrite: boolean;
  /** 卡顶的题头标签（文件题的 header），没有则 null */
  header: string | null;
  /** 文件题的选择题：选项按编号行写在卡上，「自行填写」排在最后一行 */
  choiceRows: boolean;
  /** 答题钩子登记的题（lead.dialog.source 为 hook）：全部题目，按卡上的样子画；其它来源为 null */
  hookQuestions: HookQuestion[] | null;
  /** 终端先答后这张钩子题还留着的卡：收起成一行写这句原因（「终端已先回答：…」）；没有则 null（#1449） */
  terminalFirst: string | null;
}

/** 钩子题的一个选项（lead.dialog.questions[*].options[*]，与原生卡的选项一致） */
export interface HookOption {
  label: string;
  description: string | null;
  /** 选中时在选项下面用等宽框显示 */
  preview: string | null;
}

/** 钩子题的一道题：question 是答案的键，逐字与钩子给的题面相同 */
export interface HookQuestion {
  question: string;
  /** 卡顶的题头标签 */
  header: string | null;
  /** 多选：勾选不提交，答案按选项顺序用 ", " 连接 */
  multiSelect: boolean;
  options: HookOption[];
}

/** 文件题的选项：label 是字母，name 是名字，detail 是说明（lead_questions.py 的 _card） */
function fileOptionList(raw: unknown): AskOption[] {
  if (!Array.isArray(raw)) return [];
  const out: AskOption[] = [];
  for (const item of raw) {
    const name = isObj(item) ? str(item.name) : undefined;
    // 没有名字的选项（字符串、旧数据、固定回一句的题）照旧读
    if (!isObj(item) || name === undefined) {
      out.push(...optionList([item]));
      continue;
    }
    out.push({
      key: str(item.label),
      label: name,
      reply: str(item.reply) ?? name,
      description: str(item.detail),
    });
  }
  return out;
}

/**
 * 文件题的题面末尾有「- A. 名字：说明」几行（lead_questions.py 的 _question_text），选项已经写在卡上了，
 * 这几行从题面里去掉，只删与选项逐行相同的，题面里别的文字原样留着。
 */
export function dropFileOptionLines(text: string, options: AskOption[]): string {
  const drop = new Set<string>();
  for (const option of options) {
    if (!option.key) continue;
    const line = `- ${option.key}. ${option.label}${option.description ? `：${option.description}` : ''}`;
    drop.add(line.trim());
  }
  if (drop.size === 0) return text;
  const kept = text.split('\n').filter((line) => !drop.has(line.trim()));
  return kept.join('\n').replace(/\n{3,}/g, '\n\n').trim();
}

function optionList(raw: unknown): AskOption[] {
  if (!Array.isArray(raw)) return [];
  const out: AskOption[] = [];
  for (const item of raw) {
    if (typeof item === 'string') {
      if (item.trim()) out.push({ label: item, reply: item });
    } else if (isObj(item)) {
      const given = str(item.label) ?? str(item.reply);
      if (!given) continue;
      // 「按建议：……」的整句只在建议行写一次，按钮上只写「按建议」
      const label = /^按建议\s*[：:]/.test(given) ? '按建议' : given;
      out.push({
        label,
        reply: str(item.reply) ?? label,
        description: str(item.description),
      });
    }
  }
  return out;
}

/** 题号：ask_id 形如「file:Q63」时取「Q63」；读不出来返回 null */
export function askNumber(askId: string): string | null {
  const m = /(?:^|:)(Q\d+)$/.exec(askId);
  return m ? (m[1] ?? null) : null;
}

/** 领队建议与哪个选项完全对应；对应不上返回 -1 */
export function matchRecommended(
  options: AskOption[],
  advice: string | null,
  recommended: number | undefined,
): number {
  if (recommended !== undefined && recommended >= 0 && recommended < options.length) {
    return recommended;
  }
  if (!advice) return -1;
  const wanted = advice.trim();
  return options.findIndex((o) => o.label.trim() === wanted || o.reply.trim() === wanted);
}

/** 去掉题面开头重复的标题；标题后面紧跟结束、空白、冒号或问号才算重复（旧页面 stripRepeatedTitle） */
export function stripRepeatedTitle(question: string, title: string): string {
  let body = question;
  const name = title.trim();
  if (!name) return body;
  for (let pass = 0; pass < 3; pass += 1) {
    const trimmed = body.trim();
    if (trimmed === name) return '';
    const source = body.startsWith(name) ? body : trimmed.startsWith(name) ? trimmed : '';
    if (!source) break;
    const rest = source.slice(name.length);
    if (!rest) return '';
    if (!/^[\s:：?？]/.test(rest)) break;
    body = rest.replace(/^[:：?？]/, '').trim();
  }
  return body;
}

export interface BodySplit {
  /** 去掉选项行以后的题面 */
  text: string;
  /** 能对上按钮的字母 → 那一行的文字 */
  labels: Record<string, string>;
}

const OPTION_LINE = /^\s*[-*]\s*([A-Za-z])\s*[.．、]\s*(\S.*?)\s*$/;

/**
 * 题面里写成「- A. …」「- B. …」的选项行，只在字母对得上、且只出现一次时拿到按钮上：
 * 同一个字母出现两次（两组列表，或一段语境里的列表）就整段不拆，按钮只写字母，题面原样留着。
 */
export function splitBodyOptions(text: string, options: AskOption[]): BodySplit {
  const whole: BodySplit = { text, labels: {} };
  const labelCount: Record<string, number> = {};
  for (const option of options) {
    labelCount[option.label.trim()] = (labelCount[option.label.trim()] ?? 0) + 1;
  }
  const lines = text.split('\n');
  const matches = lines.map((line) => OPTION_LINE.exec(line));
  const seen: Record<string, number> = {};
  for (const m of matches) {
    const letter = m?.[1];
    if (letter && labelCount[letter]) seen[letter] = (seen[letter] ?? 0) + 1;
  }
  if (Object.values(seen).some((n) => n > 1)) return whole;
  const bare = (value: string): string => value.replace(/[\s。.，,；;]+$/g, '');
  const labels: Record<string, string> = {};
  const kept: string[] = [];
  lines.forEach((line, at) => {
    const m = matches[at];
    const letter = m?.[1];
    const option = letter && labelCount[letter] === 1 ? options.find((o) => o.label.trim() === letter) : undefined;
    const words = m?.[2];
    if (letter && words && option && option.reply.includes(bare(words))) labels[letter] = words;
    else kept.push(line);
  });
  if (Object.keys(labels).length === 0) return whole;
  return { text: kept.join('\n').replace(/\n{3,}/g, '\n\n').trim(), labels };
}

/** 题面最后一段（用于兜底卡默认摊开的原文） */
function lastParagraph(text: string): string | null {
  const parts = text.split(/\n\s*\n/).map((p) => p.trim()).filter(Boolean);
  return parts.length > 0 ? (parts[parts.length - 1] ?? null) : null;
}

export function readAsk(raw: unknown, indexHint = 0): AskView | null {
  if (!isObj(raw)) return null;
  const question = str(raw.question);
  if (!question) return null;
  const title = str(raw.title) ?? (question.split('\n')[0] ?? question).trim();
  const askId = str(raw.ask_id) ?? str(raw.card_key) ?? title;
  const fileCard = raw.source === 'file';
  const parsed = fileCard ? fileOptionList(raw.options) : optionList(raw.options);
  const stripped = stripRepeatedTitle(question, title);
  const split: BodySplit = fileCard
    ? { text: dropFileOptionLines(stripped, parsed), labels: {} }
    : splitBodyOptions(stripped, parsed);
  const options = parsed.map((opt) => {
    const words = split.labels[opt.label];
    if (words === undefined || opt.description) return opt;
    return { ...opt, description: words };
  });
  const advice = str(raw.recommend) ?? null;
  const answered = raw.awaiting_confirm === true;
  const previousAnswer = str(raw.previous_answer) ?? null;
  const reasked = !answered && raw.reasked === true;
  const original = str(raw.original_text);
  const fallback = str(raw.fallback);
  return {
    kind: 'ask',
    key: `ask:${askId}:${indexHint}`,
    askId,
    number: askNumber(askId),
    title,
    question: (question.split('\n')[0] ?? question).trim(),
    body: split.text,
    options,
    source: original ?? str(raw.first_message) ?? null,
    explanation: str(raw.explanation) ?? null,
    pro: str(raw.pro) ?? null,
    con: str(raw.con) ?? null,
    isTask: raw.kind === 'task',
    fallbackLast: fallback && original ? lastParagraph(original) : null,
    advice,
    recommendedIndex: matchRecommended(options, advice, num(raw.recommended)),
    answered,
    answeredText: answered ? (str(raw.sent_answer) ?? null) : null,
    answeredAt: answered ? (str(raw.sent_at) ?? null) : null,
    fromAt: str(raw.from_at) ?? null,
    reasked,
    reaskedReason: raw.reasked_reason === 'lead_spoke' ? 'lead_spoke' : 'rewritten',
    previousAnswer,
    previousAnsweredAt: str(raw.previous_answer_at) ?? null,
    dismissed: raw.dismissed === true,
    dismissedAt: raw.dismissed === true ? (str(raw.dismissed_at) ?? null) : null,
    waitingMinutes: null,
    allowWrite: true,
    header: str(raw.header) ?? null,
    choiceRows: fileCard && parsed.some((o) => o.key !== undefined),
    hookQuestions: null,
    terminalFirst: null,
  };
}

/** 钩子题的选项：label 必填，说明和预览可缺 */
function hookOptionList(raw: unknown): HookOption[] {
  if (!Array.isArray(raw)) return [];
  const out: HookOption[] = [];
  for (const item of raw) {
    const label = isObj(item) ? str(item.label) : undefined;
    if (!isObj(item) || label === undefined) continue;
    out.push({
      label,
      description: str(item.description) ?? null,
      preview: str(item.preview) ?? null,
    });
  }
  return out;
}

/** 钩子题的全部题目（questions）：没有题面或选项的题跳过；读不出一道题时返回 null */
export function readHookQuestions(raw: unknown): HookQuestion[] | null {
  if (!Array.isArray(raw)) return null;
  const out: HookQuestion[] = [];
  for (const item of raw) {
    const question = isObj(item) ? str(item.question) : undefined;
    if (!isObj(item) || question === undefined) continue;
    const options = hookOptionList(item.options);
    if (options.length === 0) continue;
    out.push({
      question,
      header: str(item.header) ?? null,
      multiSelect: item.multiSelect === true,
      options,
    });
  }
  return out.length > 0 ? out : null;
}

export function readDialog(raw: unknown): AskView | null {
  if (!isObj(raw)) return null;
  const title = str(raw.question);
  const toolId = str(raw.tool_id);
  if (!title || !toolId) return null;
  // 钩子题：题目全部来自 questions；没有 questions 的旧数据退回顶层的 question、options（当作一道单选题）
  const hook = raw.source === 'hook';
  const topOptions = hook ? hookOptionList(raw.options) : [];
  const hookQuestions = hook
    ? (readHookQuestions(raw.questions) ?? (topOptions.length > 0 ? [{ question: title, header: null, multiSelect: false, options: topOptions }] : null))
    : null;
  return {
    kind: 'dialog',
    key: `dialog:${toolId}`,
    askId: toolId,
    number: null,
    title,
    question: title,
    body: '',
    options: optionList(raw.options),
    source: null,
    explanation: null,
    pro: null,
    con: null,
    isTask: false,
    fallbackLast: null,
    advice: null,
    recommendedIndex: -1,
    answered: false,
    answeredText: null,
    answeredAt: null,
    fromAt: null,
    reasked: false,
    reaskedReason: 'rewritten',
    previousAnswer: null,
    previousAnsweredAt: null,
    dismissed: false,
    dismissedAt: null,
    waitingMinutes: null,
    allowWrite: hook,
    header: null,
    choiceRows: false,
    hookQuestions,
    terminalFirst: hook ? (str(raw.abandon_reason) ?? null) : null,
  };
}

/** 已等待分钟数：按 sent_at 和当前时间算；没有 sent_at 不猜 */
export function waitingMinutes(view: AskView, nowMs: number): number | null {
  const at = view.answeredAt ? Date.parse(view.answeredAt) : Number.NaN;
  if (!Number.isFinite(at)) return null;
  return Math.max(0, Math.floor((nowMs - at) / 60000));
}

/** 「N 分钟」「H 小时 M 分钟」 */
export function spanText(minutes: number): string {
  if (minutes < 60) return `${minutes} 分钟`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m === 0 ? `${h} 小时` : `${h} 小时 ${m} 分钟`;
}

/** 催领队确认的文字：带题号与先前的回答，总长不超过 4000 字符 */
export function nudgeText(view: AskView): string {
  const head = view.number ? `${view.number}「${view.title}」` : `「${view.title}」`;
  const quote = (view.answeredText ?? '').trim();
  const clipped = quote.length > 500 ? `${quote.slice(0, 500)}…` : quote;
  const body = clipped ? `我已回答：${clipped}。` : '我已回答。';
  const title = head.length > 300 ? `${head.slice(0, 300)}…` : head;
  return `${title}${body}请确认收到。`.slice(0, 4000);
}

/** 内部字段名的形状：已知字段名，或带下划线的小写标识符 */
const FIELD_NAME = /\b(?:option|ask_id|item_id|tool_id|pane|replace|dialog|question_id)\b|\b[a-z]+(?:_[a-z]+)+\b/;

/** 后台的拒绝原因直接显示前先去掉内部字段名 */
export function friendlyError(raw: string | null | undefined, fallback: string): string {
  const text = (raw ?? '').trim();
  if (!text) return fallback;
  if (FIELD_NAME.test(text)) return fallback;
  return text;
}

// ── 发件箱里不确定、未送达的话 ────────────────────────────

export type HeldStatus = 'uncertain' | 'undelivered';

export interface HeldView {
  /** 发件箱条目编号：三个按钮都按它认 */
  id: string;
  status: HeldStatus;
  /** 条目种类：answer、chat、dialog_key 等 */
  itemKind: string;
  /** 发出的文字或按键 */
  text: string;
  /** 目标窗格屏幕尾部，最多 12 行；读不到时为空 */
  tail: string[];
  /** 进入当前状态的时刻 */
  at: string | null;
}

const TAIL_LINES = 12;

/** 发件箱条目（lead.held.items[*]）：只认不确定与未送达，其余返回 null */
export function readHeld(raw: unknown): HeldView | null {
  if (!isObj(raw)) return null;
  const id = str(raw.id);
  const status = raw.status;
  if (!id || (status !== 'uncertain' && status !== 'undelivered')) return null;
  const lines = Array.isArray(raw.screen_tail)
    ? raw.screen_tail.filter((line): line is string => typeof line === 'string')
    : [];
  return {
    id,
    status,
    itemKind: str(raw.kind) ?? 'chat',
    text: typeof raw.text === 'string' ? raw.text : '',
    tail: lines.slice(-TAIL_LINES),
    at: str(raw.status_at) ?? str(raw.created_at) ?? null,
  };
}
