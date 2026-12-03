/**
 * 钩子题的卡身：每个问题一段（题头标签、题面、编号选项行加说明、「自行填写」），卡底「提交」
 *
 * 样子照原生提问卡：单选点选即选中，多选勾选不提交，选中的选项在下面写预览。
 * 只有一道单选题时，点选项当场交出（和终端对话框题一样）；展开「自行填写」写了字后，才出现「提交」，回车也交。
 * 答案只带答了的问题，键是题目原文。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useState } from 'react';
import type { KeyboardEvent, ReactElement } from 'react';
import { Text } from '../../parts/Text';
import type { HookQuestion } from './ask-model';

export interface DialogQuestionsProps {
  questions: HookQuestion[];
  /** 离线或正在发送：选项、输入框、提交都停用 */
  disabled: boolean;
  /** 交出答案：键是题目原文，值是所选标签（多选按选项顺序用 ", " 连接，自行填写的原文放最后） */
  onSubmit: (answers: Record<string, string>) => void;
}

/** 一个问题上的选择：选中的选项下标、自行填写的原文、写的框是否展开、预览的选项 */
interface Choice {
  sel: number[];
  text: string;
  /** 自行填写的原文有效（写了字且没有被选项盖掉） */
  own: boolean;
  writeOpen: boolean;
  preview: number | null;
}

const EMPTY: Choice = { sel: [], text: '', own: false, writeOpen: false, preview: null };

/** 一个问题的答案：选中的标签按选项顺序，自行填写的原文放最后；未答返回 '' */
export function answerOf(question: HookQuestion, pick: Choice): string {
  const labels = [...pick.sel]
    .sort((a, b) => a - b)
    .map((i) => question.options[i]?.label)
    .filter((label): label is string => label !== undefined);
  const own = pick.own ? pick.text.trim() : '';
  if (own !== '') labels.push(own);
  return labels.join(', ');
}

export function DialogQuestions(props: DialogQuestionsProps): ReactElement {
  const { questions, disabled, onSubmit } = props;
  const [picks, setPicks] = useState<Choice[]>(() => questions.map(() => EMPTY));
  const answers = questions.map((q, i) => answerOf(q, picks[i] ?? EMPTY));
  const answeredCount = answers.filter((a) => a !== '').length;
  const left = questions.length - answeredCount;
  // 只有一道单选题：点选项当场交出
  const instant = questions.length === 1 && questions[0]?.multiSelect === false;
  // 只有一道单选题时，「提交」只在展开「自行填写」后出现；多题卡一直有「提交」
  const showFoot = !instant || (picks[0]?.writeOpen ?? false);

  const submitAnswers = (list: string[]): void => {
    const out: Record<string, string> = {};
    questions.forEach((q, i) => {
      const value = list[i] ?? '';
      if (value !== '') out[q.question] = value;
    });
    onSubmit(out);
  };

  // 回车等同于点「提交」；输入法组字中的回车不算
  const submitFromInput = (e: KeyboardEvent<HTMLInputElement>): void => {
    if (e.key !== 'Enter' || e.nativeEvent.isComposing) return;
    e.preventDefault();
    if (disabled || answeredCount === 0) return;
    submitAnswers(answers);
  };

  const update = (index: number, next: Choice): void => {
    setPicks((prev) => prev.map((p, i) => (i === index ? next : p)));
  };

  const choose = (index: number, optionIndex: number): void => {
    const q = questions[index];
    const cur = picks[index] ?? EMPTY;
    if (!q || disabled) return;
    if (q.multiSelect) {
      const on = cur.sel.includes(optionIndex);
      const sel = on ? cur.sel.filter((i) => i !== optionIndex) : [...cur.sel, optionIndex];
      update(index, { ...cur, sel, preview: on ? (sel[sel.length - 1] ?? null) : optionIndex });
      return;
    }
    // 单选：点选项即选中，盖掉自行填写的原文
    const next: Choice = { ...cur, sel: [optionIndex], own: false, preview: optionIndex };
    update(index, next);
    if (instant) {
      const label = q.options[optionIndex]?.label;
      if (label !== undefined) submitAnswers([label]);
    }
  };

  const writeText = (index: number, text: string): void => {
    const q = questions[index];
    const cur = picks[index] ?? EMPTY;
    if (!q) return;
    const own = text.trim() !== '';
    update(index, { ...cur, text, own, sel: own && !q.multiSelect ? [] : cur.sel, preview: own && !q.multiSelect ? null : cur.preview });
  };

  return (
    <div className="ask-dq" data-testid="ask-dialog-questions">
      {questions.map((q, index) => {
        const pick = picks[index] ?? EMPTY;
        const previewText = pick.preview !== null ? q.options[pick.preview]?.preview ?? null : null;
        return (
          <section key={`${index}-${q.question}`} className="ask-dq__item" aria-label={q.question}>
            {q.header ? <span className="ask-dq__header">{q.header}</span> : null}
            <Text as="h4" className="ask-dq__question">{q.question}</Text>
            <div className="ask-dq__options" role={q.multiSelect ? 'group' : 'radiogroup'} aria-label={q.question}>
              {q.options.map((opt, optIndex) => {
                const chosen = pick.sel.includes(optIndex);
                return (
                  <button
                    key={`${optIndex}-${opt.label}`}
                    type="button"
                    className={`ask-opt ask-dq__opt${chosen ? ' is-chosen' : ''}`}
                    role={q.multiSelect ? 'checkbox' : 'radio'}
                    aria-checked={chosen}
                    disabled={disabled}
                    onClick={() => choose(index, optIndex)}
                  >
                    <span className="ask-opt__num" aria-hidden="true">{optIndex + 1}</span>
                    <Text className="ask-opt__label">{opt.label}</Text>
                    {opt.description ? <span className="ask-opt__desc"><Text>{opt.description}</Text></span> : null}
                  </button>
                );
              })}
              {!pick.writeOpen ? (
                <button
                  type="button"
                  className="ask-opt ask-opt--write"
                  aria-expanded={false}
                  disabled={disabled}
                  onClick={() => update(index, { ...pick, writeOpen: true })}
                >
                  <Text className="ask-opt__label">自行填写</Text>
                </button>
              ) : (
                <input
                  type="text"
                  className="ask-dq__text"
                  aria-label={`${q.question}：自行填写`}
                  placeholder="自行填写"
                  autoFocus
                  value={pick.text}
                  disabled={disabled}
                  onChange={(e) => writeText(index, e.target.value)}
                  onKeyDown={submitFromInput}
                />
              )}
            </div>
            {previewText !== null ? (
              <pre className="ask-dq__preview" data-testid="ask-dq-preview"><Text>{previewText}</Text></pre>
            ) : null}
          </section>
        );
      })}
      {showFoot ? (
        <div className="ask-dq__foot">
          {left > 0 && !instant ? <span className="ask-dq__left">还有 {left} 个问题未答</span> : null}
          <button
            type="button"
            className="ask-btn ask-dq__submit"
            disabled={disabled || answeredCount === 0}
            onClick={() => submitAnswers(answers)}
          >
            提交
          </button>
        </div>
      ) : null}
    </div>
  );
}

export default DialogQuestions;
