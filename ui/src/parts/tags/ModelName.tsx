import type { ReactNode } from 'react';
import {
  type ModelRowLike,
  isCrossModel,
  modelDisplayName,
  modelTone,
} from '../../model/families';
import { spaceText } from '../../model/text';
import './tags.css';

export interface ModelNameProps {
  /** 模型名称字符串，如 'Opus 5.5'、'Gemini 3.8 Flash (High)'、'Antigravity' */
  model?: string | null;
  /** 行对象，含有 harness、model、kind、cross 等属性 */
  row?: ModelRowLike | null;
  /** 别名，同 row */
  agent?: ModelRowLike | null;
  /** 自定义子节点，若未提供则优先使用 modelDisplayName(row) 或 model */
  children?: ReactNode;
  /** 附加 CSS 类名 */
  className?: string;
  /** 是否展示跨模型鼠标提示，默认为 true */
  showCross?: boolean;
}

/**
 * 模型名称部件：展示规范格式的模型名称，携带家族色彩档位与跨模型标记
 */
export function ModelName({
  model,
  row,
  agent,
  children,
  className,
  showCross = true,
}: ModelNameProps) {
  const targetRow = row ?? agent ?? null;

  let displayText: ReactNode = '';
  if (children !== undefined && children !== null) {
    displayText = children;
  } else if (targetRow) {
    displayText = modelDisplayName(targetRow);
  } else if (model) {
    displayText = model;
  }

  if (displayText === '' || displayText === null || displayText === undefined) {
    return null;
  }

  const tone = targetRow
    ? modelTone(targetRow)
    : typeof displayText === 'string'
      ? modelTone(displayText)
      : model
        ? modelTone(model)
        : null;

  const isCross = isCrossModel(targetRow);
  const title = isCross && showCross ? '跑的不是自家模型' : undefined;

  const renderedText = typeof displayText === 'string' ? spaceText(displayText) : displayText;

  if (tone) {
    const classNames = ['mdl', className].filter(Boolean).join(' ');
    return (
      <span
        className={classNames}
        data-family={tone.family}
        data-tier={tone.tier}
        title={title}
      >
        {renderedText}
      </span>
    );
  }

  if (className || title) {
    return (
      <span className={className} title={title}>
        {renderedText}
      </span>
    );
  }

  return <>{renderedText}</>;
}

export const ModelTag = ModelName;
export default ModelName;
