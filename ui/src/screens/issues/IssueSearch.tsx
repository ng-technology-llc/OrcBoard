import { useRef, useState, type JSX, type ReactNode } from 'react';

export interface IssueSearchProps {
  /** 已确认的搜索词（写在地址里的那个） */
  q: string;
  /** 确认搜索词：输入法上屏、回车提交、普通输入时调用 */
  onChange: (q: string) => void;
  /** 胶囊框左边的放大镜图标（装饰，读屏不读） */
  icon?: ReactNode;
}

/**
 * 工单搜索框（#1658 起是胶囊样子）。输入法组字期间只显示拼音，不改筛选、不回车提交；上屏后才生效。
 * 不变式：没有类型断言（as const 除外）。
 */
export function IssueSearch({ q, onChange, icon }: IssueSearchProps): JSX.Element {
  const [draft, setDraft] = useState<string | null>(null);
  const composing = useRef(false);

  return (
    <label className="issue-search">
      <span className="visually-hidden">搜索工单</span>
      {icon ? <span className="issue-search__icon">{icon}</span> : null}
      <input
        id="issues-q"
        type="search"
        placeholder="搜索标题、编号或项目"
        autoComplete="off"
        value={draft ?? q}
        onChange={(e) => {
          const value = e.target.value;
          if (composing.current) {
            setDraft(value);
            return;
          }
          setDraft(null);
          onChange(value);
        }}
        onCompositionStart={() => {
          composing.current = true;
        }}
        onCompositionEnd={(e) => {
          composing.current = false;
          setDraft(null);
          onChange(e.currentTarget.value);
        }}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || e.nativeEvent.isComposing || e.keyCode === 229) return;
          e.preventDefault();
          onChange(e.currentTarget.value);
        }}
      />
    </label>
  );
}

export default IssueSearch;
