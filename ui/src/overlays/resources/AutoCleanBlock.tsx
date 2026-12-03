/**
 * 状态行下面的「自动清理」块（#2026，计划 #2013 2.3 节）：看板在后台检查后自己清理确定安全的项，这里照快照的 auto_clean 写。
 *
 * - 第一行「看板每 N 小时自动清理确定安全的项 · 下次约 HH:MM」：间隔按 interval_seconds 写，不写死；第二行 never_touches 原句。
 * - 暂停（paused_reason 不为空）：写原因和「领队会处理」，不写下次时间。
 * - 最近 7 天清过的逐项（时间、名字、做了什么、怎么找回），按后端给的倒序，按轮分组；最近一轮默认展开，更早的折起。
 * - 从没清过写「还没有自动清理过」；最后一行写记录文件路径。
 * - 后台没给 auto_clean（旧后台）：只写一句无法读取，不冒充上面任何一种状态。
 * 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text；页面不自己数、不自己拼原句。
 */

import { useState } from 'react';
import { clock } from '../../model/time';
import { Text } from '../../parts/Text';
import { Path, Word } from './Bits';
import { autoRounds, entryEpoch, intervalText, roundWhen, type AutoCleanEntry, type AutoRound } from './resourcesModel';
import { useView } from './viewContext';

function EntryRow({ entry }: { entry: AutoCleanEntry }): React.JSX.Element {
  const at = entryEpoch(entry);
  return (
    <li className="res-item res-auto__item" data-auto-entry={entry.id}>
      <div className="res-main">
        <p className="res-auto__head">
          {at !== null && <span className="res-auto__time">{clock(at)}</span>} <Path text={entry.name || entry.id} />{' '}
          {entry.ok ? <Word tone="green">已清理</Word> : <Word tone="amber">未清理</Word>}
        </p>
        {!entry.ok && entry.message && (
          <p className="res-fail">
            <Text>{entry.message}</Text>
          </p>
        )}
        {entry.does && (
          <p className="res-meta">
            <Text>{entry.does}</Text>
          </p>
        )}
        {entry.recover && (
          <p className="res-meta">
            <span className="res-meta__k">找回：</span>
            <Text>{entry.recover}</Text>
          </p>
        )}
      </div>
    </li>
  );
}

function Round({ round, index, open, onToggle }: { round: AutoRound; index: number; open: boolean; onToggle: () => void }): React.JSX.Element {
  const id = `res-auto-round-${index}`;
  const when = round.at === null ? '' : `${roundWhen(round.at, Date.now())} · `;
  return (
    <div className="res-auto__round">
      <button type="button" className="res-grp-t" aria-expanded={open} aria-controls={id} onClick={onToggle}>
        <span className="res-grp-name">{`${when}清理 ${round.entries.length} 项`}</span>{' '}
        <span className="res-grp-ar" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>
      <ul className="res-list" id={id} hidden={!open}>
        {round.entries.map((entry, i) => (
          <EntryRow key={`${i}-${entry.at}-${entry.id}`} entry={entry} />
        ))}
      </ul>
    </div>
  );
}

export function AutoCleanBlock(): React.JSX.Element | null {
  const view = useView();
  const data = view.panel.data;
  // 展开了哪几轮；没点过时只展开最近一轮
  const [opened, setOpened] = useState<Record<number, boolean>>({});
  if (!data) return null;
  const auto = data.autoClean;
  if (!auto) {
    if (data.checkedAt === null) return null;
    return (
      <div className="res-auto" role="region" aria-label="自动清理">
        <h2 className="res-h">自动清理</h2>
        <p className="res-note">无法读取自动清理的状态</p>
      </div>
    );
  }
  const paused = auto.pausedReason;
  const every = auto.intervalSeconds !== null ? `看板${intervalText(auto.intervalSeconds)}自动清理确定安全的项` : '看板定时自动清理确定安全的项';
  const next = !paused && auto.nextRunAt !== null ? ` · 下次约 ${clock(auto.nextRunAt)}` : '';
  const rounds = autoRounds(auto.recent, auto.intervalSeconds);
  const isOpen = (i: number): boolean => opened[i] ?? i === 0;
  return (
    <div className="res-auto" role="region" aria-label="自动清理">
      <h2 className="res-h">自动清理</h2>
      <p className="res-note">{`${every}${next}`}</p>
      {paused && (
        <p className="res-note res-auto__paused">
          <Text>{paused}</Text>
          {' · 领队会处理'}
        </p>
      )}
      {auto.neverTouches && (
        <p className="res-note">
          <Text>{auto.neverTouches}</Text>
        </p>
      )}
      {rounds.length === 0 ? (
        <p className="res-note">{auto.lastRunAt === null ? '还没有自动清理过' : '最近 7 天未自动清理任何项'}</p>
      ) : (
        rounds.map((round, i) => (
          <Round key={`${i}-${round.at ?? ''}`} round={round} index={i} open={isOpen(i)} onToggle={() => setOpened((old) => ({ ...old, [i]: !isOpen(i) }))} />
        ))
      )}
      {auto.logPath && (
        <p className="res-note res-auto__log">
          <span className="res-meta__k">记录文件：</span>
          <Text>{auto.logPath}</Text>
        </p>
      )}
    </div>
  );
}
