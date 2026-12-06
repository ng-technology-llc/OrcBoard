/**
 * 工作台页头（≥1024 的排法）：项目名、紧随其下的现状一句话、领队那一行（名字、状态词、模型、元信息），
 * 右侧「打开终端」（触屏不显示，不展示单键快捷键）与「设置 ▾」（里面是领队的模型）。
 */

import { useEffect, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { leadInspectAction } from '../../../actions/lead-inspect';
import { useAction } from '../../../actions/useAction';
import { BOARD_QUERY_KEY } from '../../../api/board';
import { postJSON } from '../../../api/client';
import type { Board } from '../../../api/types';
import { ModelName } from '../../../parts/tags';
import { StatusWord } from '../../../parts/words';
import { Text } from '../../../parts/Text';
import { lazyPart } from '../lazy-part';
import { useWorkbenchPanel } from '../panel-control';
import type { PanelSegment } from '../panel/model';
import type { LeadSettingsProps } from './LeadSettings';
import { hasLeadMeta, leadMeta, leadMonitorView, modelChangeView, type LeadData } from './view';

const LEAD_SEGMENT: PanelSegment = 'lead'; // copy-ok: 段的标识，不是界面文字

/** 领队设置：点开「设置 ▾」才从 extras 按需下载（#2558） */
const LeadSettings = lazyPart<LeadSettingsProps>(
  () => import('../extras').then((m) => ({ default: m.LeadSettings })),
  { placeholder: <div data-screen-loading="" hidden /> },
);

export interface LeadHeaderProps {
  ws: string;
  projectName: string;
  lead: LeadData;
  /** 看板数据：「设置 ▾」里的「异常自动转交领队」开关从这里取值 */
  board?: Board;
  /** 断线：会失败的动作全部停用 */
  offline?: boolean;
}

export function LeadHeader({ ws, projectName, lead, board, offline = false }: LeadHeaderProps) {
  const meta = leadMeta(lead);
  const mon = leadMonitorView(lead);
  const panel = useWorkbenchPanel();
  const queryClient = useQueryClient();
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [termError, setTermError] = useState<string | null>(null);
  const [inspectStarted, setInspectStarted] = useState(false);
  const settingsButtonRef = useRef<HTMLButtonElement | null>(null);
  const change = modelChangeView(lead);
  const headline = lead.report?.headline ?? '';

  useEffect(() => {
    setInspectStarted(false);
  }, [mon?.checkedAt, mon?.inspectStatus]);

  const inspect = useAction(leadInspectAction, {
    isOffline: offline,
    cooldownMs: 0,
    onSuccess: (res) => {
      setInspectStarted(res.started || res.inspect_status === 'running');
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

  return (
    <header className="wb-head" data-ws={ws}>
      <div className="wb-head-main">
        <h1 className="wb-proj">
          <a href={`#${ws}`} className="wb-proj-link">
            <Text>{projectName}</Text>
          </a>
        </h1>
        {headline ? (
          <p className="wb-status-line">
            <Text>{headline}</Text>
          </p>
        ) : null}
        <div className="wb-lead-line">
          <span className="wb-lead-name">
            <Text>{lead.name}</Text>
          </span>
          {lead.label ? (
            <span className="wb-lead-state">
              <Text>{lead.label}</Text>
            </span>
          ) : null}
          {change ? (
            <span className="wb-lead-model">
              <Text>{`模型 ${change.since} 起改为 `}</Text>
              <ModelName model={change.model} />
            </span>
          ) : lead.model ? (
            <span className="wb-lead-model">
              <ModelName model={lead.model} />
            </span>
          ) : null}
          {hasLeadMeta(meta) ? (
            <span className="wb-lead-meta">
              {meta.tab ? (
                <span className="wb-lead-tab">
                  <Text>{meta.tab}</Text>
                </span>
              ) : null}
              {meta.context !== null || meta.contextUsed !== null ? (
                <span className="wb-ctx">
                  {meta.context !== null ? <span>上下文 {meta.context}%</span> : null}
                  {meta.contextUsed !== null ? (
                    <span className="wb-ctx-used">
                      {' '}
                      <Text>{meta.contextUsed}</Text>
                    </span>
                  ) : null}
                  {meta.context !== null ? (
                    <span className="wb-ctx-bar" aria-hidden="true">
                      <span className="wb-ctx-fill" style={{ width: `${Math.min(100, Math.max(0, meta.context))}%` }} />
                    </span>
                  ) : null}
                </span>
              ) : null}
            </span>
          ) : null}
          {mon ? (
            panel ? (
              <button
                type="button"
                className="wb-link"
                data-testid="wb-monitor-open"
                data-monitor-level={mon.level}
                onClick={() => panel.openPanel(LEAD_SEGMENT)}
                style={{ textDecoration: 'none', gap: '4px' }}
              >
                <StatusWord status={{ tone: mon.tone, mark: `${mon.mark} `, word: mon.badge }} offline={offline} />
                {mon.level !== 'normal' && mon.reason ? <Text>{` · ${mon.reason}`}</Text> : null}
              </button>
            ) : (
              <span data-testid="wb-monitor-status" data-monitor-level={mon.level}>
                <StatusWord status={{ tone: mon.tone, mark: `${mon.mark} `, word: mon.badge }} offline={offline} />
                {mon.level !== 'normal' && mon.reason ? <Text>{` · ${mon.reason}`}</Text> : null}
              </span>
            )
          ) : null}
        </div>
      </div>
      <div className="wb-head-actions">
        <button
          type="button"
          className="wb-term"
          data-testid="wb-monitor-inspect"
          disabled={offline || inspecting}
          onClick={() => void inspect.run({ project: ws })}
        >
          {inspecting ? '正在巡检…' : '立即巡检'}
        </button>
        <button type="button" className="wb-term" disabled={offline} onClick={() => void openTerminal()}>
          打开终端
        </button>
        <div className="wb-settings">
          <button
            ref={settingsButtonRef}
            type="button"
            className="wb-link"
            aria-haspopup="menu"
            aria-expanded={settingsOpen}
            disabled={offline}
            onClick={() => setSettingsOpen((v) => !v)}
          >
            设置 ▾
          </button>
          {settingsOpen ? (
            <div
              className="wb-settings-menu"
              role="menu"
              aria-label="设置"
              onKeyDown={(e) => {
                if (e.key !== 'Escape') return;
                e.preventDefault();
                setSettingsOpen(false);
                settingsButtonRef.current?.focus();
              }}
            >
              <LeadSettings
                board={board}
                ws={ws}
                lead={lead}
                offline={offline}
                onModelChosen={() => setSettingsOpen(false)}
              />
            </div>
          ) : null}
        </div>
      </div>
      {termError ? (
        <p className="wb-head-error" role="alert">
          <Text>{termError}</Text>
        </p>
      ) : null}
    </header>
  );
}
