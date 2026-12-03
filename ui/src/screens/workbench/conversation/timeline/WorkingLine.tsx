/**
 * 领队在工作时对话最末的一行：「领队工作中 · 3 分钟：当前步骤」，前面一个转动的 ✻。空闲时不出现。
 * ✻ 单独放在这一行前面，这一行自己的文字以「领队工作中」开头。
 */

import { Text } from '../../../../parts/Text';
import type { Lead } from '../../../../api/types';

const TOOL_WORDS: Record<string, string> = {
  Read: '读取',
  Edit: '修改',
  Write: '写入',
  Bash: '执行命令',
  Grep: '搜索',
  Glob: '查找文件',
  Task: '派工人',
  WebFetch: '读网页',
  WebSearch: '搜索网页',
};

export function workingText(lead: NonNullable<Lead>): string {
  const seconds = typeof lead.for_seconds === 'number' ? lead.for_seconds : 0;
  const minutes = Math.floor(seconds / 60);
  const time = minutes >= 1 ? ` · ${minutes} 分钟` : '';
  const act = lead.activity;
  let doing = '';
  if (act?.tool_running && act.tool) {
    doing = `正在${TOOL_WORDS[act.tool] ?? act.tool}${act.what ? `：${act.what}` : ''}`;
  } else if (act?.said) {
    doing = act.said.trim();
  }
  return `领队工作中${time}${doing ? `：${doing}` : ''}`;
}

export function WorkingLine({ lead }: { lead: NonNullable<Lead> }) {
  if (lead.status !== 'working') return null;
  return (
    <>
      <span className="glyph-spinning wbt-work-glyph" aria-hidden="true">
        ✻
      </span>
      <p className="wbt-working" role="status">
        <Text>{workingText(lead)}</Text>
      </p>
    </>
  );
}
