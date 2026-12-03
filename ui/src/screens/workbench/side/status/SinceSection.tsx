import React, { useState, useEffect, useRef } from 'react';
import type { Project } from '../../../../api/types';
import { useBoard } from '../../../../api/board';
import { readLeadSeenAt, writeLeadSeenAt } from '../../../../api/storage';
import { clock } from '../../../../model/time';
import { doneSinceCount, leadReplySince } from '../../../../model/since';
import { countProjectUnhandled } from '../../../../model/counts';

interface SinceSectionProps {
  project?: Project;
  ws: string;
  /** 点「新增异常」时的去处；不给就在本页里找 #lp-anoms（手机对话以外的页签要自己切过去，#1189） */
  onJumpToAnoms?: () => void;
  /** 并成一行（右栏现状块用）：「新动态（13:41 起）：完成 50 · 新增异常 2 · 领队回复 0」；不给就是手机那份的分行 */
  oneLine?: boolean;
  /**
   * 卸载、换项目、页面藏起来时记下「离开时刻」（下次的起点）。「工人和需求」面板里那一份不记（#1642）：
   * 收起面板、换一段不算离开这个项目，只读不写。不给照旧记。
   */
  recordLeave?: boolean;
}

const FIVE_MIN_MS = 5 * 60 * 1000;

/** 这个项目的基准时刻：浏览器里记过就用记的；没记过是两小时前 */
function seenAtOf(ws: string): number {
  const stored = readLeadSeenAt(ws);
  return stored > 0 ? stored : Date.now() - 7200e3;
}

/**
 * 这个项目「上次查看之后」的基准时刻；recordLeave 时还在卸载、换项目、页面藏起来超过 5 分钟时记下离开时刻（下次的起点）。
 * 新动态那一块自己用；手机聊天页（#1644）在页上一直挂着记离开，1024 起由工作台根记（#1643），面板里那一份只读。
 */
export function useLeadSeenAt(ws: string, recordLeave = true): number {
  // 基准时刻记着是哪个项目（ws）的：换了项目就按新的 ws 重读，不沿用上一个项目的时刻
  const [seen, setSeen] = useState<{ ws: string; at: number }>(() => ({ ws, at: seenAtOf(ws) }));
  const seenAt = seen.ws === ws ? seen.at : seenAtOf(ws);

  // 刚在卸载或换项目时记下的离开时刻，以及它覆盖掉的原值（开发模式下 StrictMode 会立刻卸载再挂载一次，要撤回）
  const justLeft = useRef<{ ws: string; prev: number } | null>(null);
  // 只读时上一次按哪个项目读的
  const readOnlyWs = useRef(ws);

  useEffect(() => {
    // 只读：按这个项目记着的时刻显示，不记离开。换到这个项目时照样重读一次记录：离开时刻由别处记下（宽屏由工作台根记，#1643），
    // 不重读的话切到别的项目再切回来，显示的还是第一次挂上时读到的旧起点。
    // 只在真换了项目时重读：同一个项目的重新挂载（开发模式 StrictMode 的模拟卸载）这一刻，别处记下的「离开」还没撤回
    if (!recordLeave) {
      if (readOnlyWs.current !== ws) setSeen({ ws, at: seenAtOf(ws) });
      readOnlyWs.current = ws;
      return undefined;
    }
    // 紧接着同一个项目的重新挂载：是模拟的卸载，不算离开，撤回刚记下的时刻
    const undo = justLeft.current;
    justLeft.current = null;
    if (undo && undo.ws === ws) writeLeadSeenAt(ws, undo.prev);
    // 每次换到这个项目都按它的记录重读（之前记着的 ws 可能正好是这一个，那个时刻已经旧了）
    setSeen({ ws, at: seenAtOf(ws) });

    let leaveTime: number | null = null;

    const handleVisibilityChange = () => {
      if (document.visibilityState === 'hidden') {
        leaveTime = Date.now();
      } else if (document.visibilityState === 'visible') {
        const now = Date.now();

        // 页面藏起来超过 5 分钟，算一次离开：起点是藏起来的那一刻
        if (leaveTime && now - leaveTime >= FIVE_MIN_MS) {
          writeLeadSeenAt(ws, leaveTime);
          setSeen({ ws, at: leaveTime });
        } else {
          const stored = readLeadSeenAt(ws);
          if (stored > 0) setSeen({ ws, at: stored });
        }
      }
    };

    document.addEventListener('visibilitychange', handleVisibilityChange);
    return () => {
      document.removeEventListener('visibilitychange', handleVisibilityChange);
      // 离开工作台（卸载），或者换到别的项目（ws 变了），都记下这个项目的离开时刻
      const prev = readLeadSeenAt(ws);
      writeLeadSeenAt(ws, Date.now());
      justLeft.current = { ws, prev };
    };
  }, [ws, recordLeave]);
  return seenAt;
}

export const SinceSection: React.FC<SinceSectionProps> = ({ project, ws, onJumpToAnoms, oneLine = false, recordLeave = true }) => {
  const { data: board } = useBoard();
  // 完成记录只给最近一天（看板的 done_since 是数据起点，在看板响应的顶层）
  const doneSince = typeof board?.done_since === 'string' ? board.done_since : null;

  const seenAt = useLeadSeenAt(ws, recordLeave);

  // 数据起点晚于基准时刻：标题写数据起点，并注明只有最近一天
  const floorMs = doneSince ? Date.parse(doneSince) : NaN;
  const clamped = Number.isFinite(floorMs) && seenAt < floorMs;
  const clockText = clock(clamped ? floorMs : seenAt);

  // 完成、领队回复只算基准时刻之后的（model/since）；新增异常仍是无人处理的异常总数，和首页同一份（D-8），
  // 「只算基准之后出现的」待领队定（#1498）
  const doneCount = doneSinceCount(project, seenAt);
  const anomsCount = countProjectUnhandled(project);
  const repliesCount = leadReplySince(project, seenAt);

  const handleJumpToAnoms = () => {
    if (onJumpToAnoms) {
      onJumpToAnoms();
      return;
    }
    const el = document.getElementById('lp-anoms');
    if (el) {
      el.focus();
      el.scrollIntoView?.({ behavior: 'smooth', block: 'nearest' });
    }
  };

  if (oneLine) {
    return (
      <section className="lp-since lp-since-line" data-lead-block="since" aria-label="新动态">
        <p className="ls-t lp-since-text">
          新动态
          <span className="ls-n">（{clockText} 起）</span>
          {clamped ? <span className="ls-n">（最近一天）</span> : null}
          ：<span className="lp-nowrap">完成 {doneCount} 项</span> ·{' '}
          {anomsCount > 0 ? (
            <button type="button" className="lp-goto-anoms lp-nowrap" onClick={handleJumpToAnoms}>
              <span className="status-mark" data-tone="amber">
                ▲
              </span>
              新增异常 {anomsCount} 处
            </button>
          ) : (
            <span className="lp-nowrap">新增异常 0 处</span>
          )}{' '}
          · <span className="lp-nowrap">领队回复 {repliesCount} 条</span>
        </p>
      </section>
    );
  }

  return (
    <section className="lp-since" data-lead-block="since" aria-label="新动态">
      <div className="ls-reg-h">
        <h2>
          新动态
          <span className="ls-n" style={{ fontWeight: 400, marginLeft: '8px', fontSize: '15px' }}>
            （{clockText} 起）
          </span>
          {clamped ? (
            <span className="ls-n" style={{ fontWeight: 400, marginLeft: '8px', fontSize: '15px' }}>
              （最近一天）
            </span>
          ) : null}
        </h2>
      </div>

      <div className="lp-since-stats" style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
        <div className="ls-t">完成 {doneCount} 项</div>

        {anomsCount > 0 ? (
          <div>
            <button
              type="button"
              className="lp-goto-anoms ls-t"
              onClick={handleJumpToAnoms}
              style={{ padding: '4px 0' }}
            >
              <span className="status-mark" data-tone="amber">
                ▲
              </span>
              新增异常 {anomsCount} 处
            </button>
          </div>
        ) : (
          <div className="ls-t">新增异常 0 处</div>
        )}

        <div className="ls-t">领队回复 {repliesCount} 条</div>
      </div>
    </section>
  );
};
