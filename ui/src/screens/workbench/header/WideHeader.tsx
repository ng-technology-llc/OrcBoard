/**
 * 宽屏（≥1024）聊天页页头（#1645，样稿 A；方案 #1621 2.2）：64 高，居中 40 圆头像、项目名（17 加粗，点了进项目页）、
 * 下一行 15 灰「领队空闲 · N 个工人工作中」。右上角是「⋯」，紧挨着工作台根放的「工人和需求」圆按钮（#1643）。
 * 「⋯」里两项：「打开终端」（触屏不放：打开的是 Mac 上的终端，人不在电脑前看不到）、「领队设置」（打开面板到「领队」段）。
 * 原来页头上的现状一句、领队一行（状态词、模型、上下文、终端页签名）、简报都在面板「领队」段里（#1642），这里不再写。
 * 不变式：除 as const 外没有类型断言；后台字符串经 parts/Text。
 */

import { useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { leadInspectAction } from '../../../actions/lead-inspect';
import { useAction } from '../../../actions/useAction';
import { BOARD_QUERY_KEY } from '../../../api/board';
import { postJSON } from '../../../api/client';
import type { Project } from '../../../api/types';
import { avatarText } from '../../../model/avatarText';
import { StatusWord } from '../../../parts/words';
import { Text } from '../../../parts/Text';
import { MenuButton, MenuItem } from '../../../ui/MenuButton';
import { useClaimPageHead } from '../../../ui/PageHead';
import { useWorkbenchPanel } from '../panel-control';
import type { PanelSegment } from '../panel/model';
import { benchStateText, leadMonitorView, type LeadData } from './view';

/** 「领队设置」打开面板到这一段 */
const LEAD_SEGMENT: PanelSegment = 'lead'; // copy-ok: 段的标识，不是界面文字

export interface WideHeaderProps {
  ws: string;
  project: Project;
  lead: LeadData;
  /** 断线：「打开终端」停用 */
  offline?: boolean;
}

/** 「⋯」的图标：22 的三个圆点 */
function MoreIcon() {
  return (
    <svg viewBox="0 0 22 22" fill="currentColor" aria-hidden="true" focusable="false">
      <circle cx="5" cy="11" r="1.6" />
      <circle cx="11" cy="11" r="1.6" />
      <circle cx="17" cy="11" r="1.6" />
    </svg>
  );
}

/** 触屏（粗指针）不放「打开终端」，判据和答题卡「⋯」里的同一项一样 */
function isTouchPointer(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia('(pointer: coarse)').matches;
}

export function WideHeader({ ws, project, lead, offline = false }: WideHeaderProps) {
  useClaimPageHead();
  const panel = useWorkbenchPanel();
  const queryClient = useQueryClient();
  const [termError, setTermError] = useState<string | null>(null);
  const [inspectNotice, setInspectNotice] = useState<string | null>(null);
  const [inspectStarted, setInspectStarted] = useState(false);
  const name = project.name || project.id;
  const showTerminal = !isTouchPointer();
  const mon = leadMonitorView(lead);

  useEffect(() => {
    setInspectStarted(false);
  }, [mon?.checkedAt, mon?.inspectStatus]);

  const inspect = useAction(leadInspectAction, {
    isOffline: offline,
    cooldownMs: 0,
    onSuccess: (res) => {
      setInspectStarted(res.started || res.inspect_status === 'running');
      setInspectNotice(
        !res.started && res.inspect_status !== 'running'
          ? '未启动巡检：当前无可用异构模型或正在排队'
          : null,
      );
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
    },
  });

  const inspecting = inspect.isLoading || inspectStarted || mon?.inspectStatus === 'running';

  async function openTerminal() {
    setTermError(null);
    try {
      await postJSON('/api/focus', { pane: lead.pane });
    } catch (err) {
      setTermError(err instanceof Error ? `无法打开终端：${err.message}` : '无法打开终端');
    }
  }

  async function runInspect() {
    setInspectNotice(null);
    await inspect.run({ project: project.id });
  }

  return (
    <header className="wb-head wb-head--wide" data-ws={ws}>
      {/* 头像、名字、状态这一整组是一个进项目页的链接：可点范围就是这一组（至少 44 高） */}
      <a href={`#${ws}`} className="wb-ident wb-proj-link">
        <span className="wb-avatar" data-initials={avatarText(name)} aria-hidden="true" />
        <span className="wb-who">
          <h1 className="wb-proj" data-page-title="true">
            <Text>{name}</Text>
          </h1>
          <span className="wb-bench-state" data-bench-state="">
            {benchStateText(project)}
          </span>
        </span>
      </a>
      {mon ? (
        <div
          className="wb-monitor-bar"
          data-testid="wb-monitor-status"
          data-monitor-level={mon.level}
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'center',
            gap: '4px 12px',
            marginTop: '8px',
            maxWidth: '100%',
            fontSize: 'var(--fs-meta, 15px)',
          }}
        >
          {panel ? (
            <button
              type="button"
              className="wb-link"
              data-testid="wb-monitor-open"
              onClick={() => panel.openPanel(LEAD_SEGMENT)}
              style={{
                textDecoration: 'none',
                gap: '6px',
                maxWidth: '100%',
              }}
            >
              <StatusWord
                status={{ tone: mon.tone, mark: `${mon.mark} `, word: mon.badge }}
                offline={offline}
              />
              {mon.dispatchPaused ? (
                <span style={{ color: 'var(--amber)', fontWeight: 600 }}>
                  {mon.mergePaused ? '· 已暂停派单与自动合并' : '· 已暂停派单'}
                </span>
              ) : null}
              {mon.level !== 'normal' && mon.reason ? (
                <span style={{ color: 'var(--ink)' }}>
                  {'· '}
                  <Text>{mon.reason}</Text>
                </span>
              ) : null}
              {inspecting ? <span style={{ color: 'var(--ink-2)' }}>· 正在巡检…</span> : null}
            </button>
          ) : (
            <StatusWord
              status={{ tone: mon.tone, mark: `${mon.mark} `, word: mon.badge }}
              offline={offline}
            />
          )}
          <button
            type="button"
            className="wb-link"
            data-testid="wb-monitor-inspect"
            disabled={offline || inspecting}
            onClick={() => void runInspect()}
          >
            {inspecting ? '正在巡检…' : '立即巡检'}
          </button>
        </div>
      ) : null}
      {showTerminal || panel || mon ? (
        <div className="wb-head-more">
          <MenuButton aria-label="更多操作" icon={<MoreIcon />} align="end" data-testid="wb-head-more">
            {showTerminal ? (
              <MenuItem disabled={offline} onSelect={() => void openTerminal()}>
                打开终端
              </MenuItem>
            ) : null}
            <MenuItem disabled={offline || inspecting} onSelect={() => void runInspect()}>
              {inspecting ? '正在巡检…' : '立即巡检'}
            </MenuItem>
            {panel ? <MenuItem onSelect={() => panel.openPanel(LEAD_SEGMENT)}>领队设置</MenuItem> : null}
          </MenuButton>
        </div>
      ) : null}
      {termError ? (
        <p className="wb-head-error" role="alert">
          <Text>{termError}</Text>
        </p>
      ) : null}
      {inspect.errorMessage ? (
        <p className="wb-head-error" role="alert">
          <Text>{inspect.errorMessage}</Text>
        </p>
      ) : null}
      {inspectNotice ? (
        <p className="wb-head-error" role="status">
          <Text>{inspectNotice}</Text>
        </p>
      ) : null}
    </header>
  );
}

export default WideHeader;
