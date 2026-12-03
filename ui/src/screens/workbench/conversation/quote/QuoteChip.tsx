/**
 * 发送框上方的引用片段：被引用的话（最多两行）和「×」取消引用。
 */

import { Text } from '../../../../parts/Text';

export interface QuoteChipProps {
  text: string;
  onClear: () => void;
}

export function QuoteChip({ text, onClear }: QuoteChipProps) {
  return (
    <div className="wbq-chip" data-testid="wb-quote">
      <Text className="wbq-chip-text">{text}</Text>
      <button type="button" className="wbq-chip-clear" aria-label="取消引用" onClick={onClear}>
        ×
      </button>
    </div>
  );
}
