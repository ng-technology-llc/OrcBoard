/**
 * 面板「领队」段里的领队监控诊断卡（#251）：
 * 展示三档健康状态、巡检时间与结论依据、未忽略诊断项、纠偏草稿，并提供
 * 「立即巡检」「发送纠偏」「交接换窗」「暂停派单（含一并暂停自动合并）」「恢复派单」「忽略」全部交互。
 * 不变式：除 as const 外没有类型断言；后台字符串经 parts/Text；通过 drafts.ts setDraft 填入发送框。
 */

import { useEffect, useState, type JSX } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { leadInspectAction } from '../../../actions/lead-inspect';
import { leadMonitorAction } from '../../../actions/lead-monitor';
import { useAction } from '../../../actions/useAction';
import { BOARD_QUERY_KEY } from '../../../api/board';
import { setDraft } from '../../../api/drafts';
import { getLeadHealth, type LeadMonitorLevel, type LeadMonitorReasonData } from '../../../api/guards';
import type { Lead } from '../../../api/types';
import { clock } from '../../../model/time';
import { Text } from '../../../parts/Text';
import { StatusWord } from '../../../parts/words';
import { InlineConfirm } from '../../../ui/feedback/InlineConfirm';
import { leadMonitorView } from '../header/view';

export interface LeadMonitorCardProps {
  projectId: string;
  pane: string;
  lead: NonNullable<Lead>;
  offline?: boolean;
  onFilled?: () => void;
}

const LEVEL_META: Record<LeadMonitorLevel, { tone: 'red' | 'amber' | 'green'; mark: string; badge: string }> = {
  red: { tone: 'red', mark: '●', badge: '需介入' },
  amber: { tone: 'amber', mark: '▲', badge: '预警' },
  normal: { tone: 'green', mark: '✓', badge: '正常' },
};

function maxReasonLevel(reasons: readonly LeadMonitorReasonData[]): LeadMonitorLevel {
  if (reasons.some((r) => r.level === 'red')) return 'red';
  if (reasons.some((r) => r.level === 'amber')) return 'amber';
  return 'normal';
}

export function LeadMonitorCard({
  projectId,
  pane,
  lead,
  offline = false,
  onFilled,
}: LeadMonitorCardProps): JSX.Element {
  const queryClient = useQueryClient();
  const rawMonitor = getLeadHealth(lead)?.monitor;
  const mon = leadMonitorView(lead);

  const [inspectStarted, setInspectStarted] = useState(false);
  const [inspectNotice, setInspectNotice] = useState<string | null>(null);
  const [pausedOverride, setPausedOverride] = useState<{ dispatch: boolean; merge: boolean } | null>(null);
  const [pauseMerge, setPauseMerge] = useState(false);
  const [ignoredKeys, setIgnoredKeys] = useState<string[]>([]);
  const [handoverNote, setHandoverNote] = useState<{ kind: 'progress' | 'done' | 'error'; text: string } | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const checkedAt = mon?.checkedAt ?? '';
  const inspectStatus = mon?.inspectStatus ?? 'idle';
  const rawDispatchPaused = mon?.dispatchPaused ?? false;
  const rawMergePaused = mon?.mergePaused ?? false;
  const rawReasons = rawMonitor?.reasons ?? [];
  const rawReasonsKey = rawReasons.map((r) => `${r.key}:${r.fingerprint ?? ''}`).join('|');

  useEffect(() => {
    setInspectStarted(false);
  }, [checkedAt, inspectStatus]);

  useEffect(() => {
    setPausedOverride(null);
  }, [checkedAt, rawDispatchPaused, rawMergePaused]);

  useEffect(() => {
    setIgnoredKeys([]);
  }, [checkedAt, rawReasonsKey]);

  const inspect = useAction(leadInspectAction, {
    isOffline: offline,
    cooldownMs: 0,
    onSuccess: (res) => {
      const running = res.started || res.inspect_status === 'running';
      setInspectStarted(running);
      setInspectNotice(
        !res.started && res.inspect_status !== 'running'
          ? '未启动巡检：当前无可用异构模型或正在排队'
          : null,
      );
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
    },
  });

  const monitorAct = useAction(leadMonitorAction, {
    isOffline: offline,
    cooldownMs: 0,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
    },
    onError: (err) => {
      setActionError(err.message || '操作失败');
    },
  });

  const inspecting = inspect.isLoading || inspectStarted || inspectStatus === 'running';
  const dispatchPaused = pausedOverride ? pausedOverride.dispatch : rawDispatchPaused;
  const mergePaused = pausedOverride ? pausedOverride.merge : rawMergePaused;
  const visibleReasons = rawReasons.filter((r) => !ignoredKeys.includes(r.key));
  const effectiveLevel: LeadMonitorLevel =
    ignoredKeys.length > 0 ? maxReasonLevel(visibleReasons) : (mon?.level ?? 'normal');
  const effectiveMeta = LEVEL_META[effectiveLevel];
  const lastInspectLabel = mon?.lastInspectAt ? clock(mon.lastInspectAt) : '';
  const draftNudge = (mon?.draftNudge ?? '').trim();

  async function handleInspect(): Promise<void> {
    setInspectNotice(null);
    await inspect.run({ project: projectId });
  }

  async function handleIgnore(reasonKey: string): Promise<void> {
    setActionError(null);
    const res = await monitorAct.run({ project: projectId, action: 'ignore', reason_key: reasonKey });
    if (res?.ok) {
      setIgnoredKeys((prev) => (prev.includes(reasonKey) ? prev : [...prev, reasonKey]));
    } else if (res && !res.ok) {
      setActionError(res.error || '忽略操作未完成');
    }
  }

  async function handlePause(): Promise<void> {
    setActionError(null);
    const res = await monitorAct.run({ project: projectId, action: 'pause', pause_merge: pauseMerge });
    if (res?.ok) {
      setPausedOverride({
        dispatch: res.dispatch_paused ?? true,
        merge: res.merge_paused ?? pauseMerge,
      });
      setPauseMerge(false);
    } else if (res && !res.ok) {
      setActionError(res.error || '暂停派单失败');
    }
  }

  async function handleResume(): Promise<void> {
    setActionError(null);
    const res = await monitorAct.run({ project: projectId, action: 'resume' });
    if (res?.ok) {
      setPausedOverride({
        dispatch: res.dispatch_paused ?? false,
        merge: res.merge_paused ?? false,
      });
    } else if (res && !res.ok) {
      setActionError(res.error || '恢复派单失败');
    }
  }

  async function handleHandover(): Promise<void> {
    setActionError(null);
    setHandoverNote({ kind: 'progress', text: '正在交接换窗…' });
    const res = await monitorAct.run({ project: projectId, action: 'handover' });
    if (!res) {
      setHandoverNote({ kind: 'error', text: monitorAct.errorMessage || '交接换窗失败' });
      return;
    }
    if (!res.ok) {
      setHandoverNote({ kind: 'error', text: res.error || '交接换窗失败' });
      return;
    }
    setHandoverNote({
      kind: 'done',
      text: res.status ? `已发起交接换窗（${res.status}）` : '已发起交接换窗',
    });
  }

  function handleFillDraft(): void {
    setActionError(null);
    if (!draftNudge) return;
    if (!pane) {
      setActionError('这位领队的窗格已不存在');
      return;
    }
    setDraft(pane, draftNudge);
    onFilled?.();
  }

  return (
    <section
      className="lead-panel__group lead-monitor"
      data-panel-group="lead-monitor"
      data-testid="lead-monitor-card"
      data-monitor-level={effectiveLevel}
      aria-labelledby="lead-monitor-title"
    >
      <h3 id="lead-monitor-title" className="group-title">
        领队诊断
      </h3>
      <div className="group lead-monitor__card">
        <div className="lead-monitor__head">
          <div className="lead-monitor__badges">
            <StatusWord
              status={{
                tone: effectiveMeta.tone,
                mark: `${effectiveMeta.mark} `,
                word: effectiveMeta.badge,
              }}
              offline={offline}
              data-testid="lead-monitor-level"
            />
            {dispatchPaused ? (
              <span className="lead-monitor__paused" data-testid="lead-monitor-paused">
                {mergePaused ? '已暂停派单与自动合并' : '已暂停派单'}
              </span>
            ) : null}
            {inspecting ? (
              <span className="lead-monitor__running" data-testid="lead-monitor-running">
                正在巡检…
              </span>
            ) : null}
          </div>
          <button
            type="button"
            className="lead-monitor__btn lead-monitor__btn--secondary"
            data-testid="lead-monitor-inspect"
            disabled={offline || inspecting}
            onClick={() => void handleInspect()}
          >
            {inspecting ? '正在巡检…' : '立即巡检'}
          </button>
        </div>

        <p className="lead-monitor__meta" data-testid="lead-monitor-inspect-time">
          {lastInspectLabel
            ? `上次巡检 ${lastInspectLabel}`
            : inspectStatus === 'failed'
              ? '上次巡检未完成'
              : '未巡检过'}
        </p>

        {mon?.inspectSummary ? (
          <p className="lead-monitor__summary" data-testid="lead-monitor-summary">
            <Text>{mon.inspectSummary}</Text>
          </p>
        ) : null}

        {mon?.inspectReasons && mon.inspectReasons.length > 0 ? (
          <ul className="lead-monitor__evidence" data-testid="lead-monitor-evidence">
            {mon.inspectReasons.map((item, idx) => (
              <li key={`${idx}:${item}`}>
                <Text>{item}</Text>
              </li>
            ))}
          </ul>
        ) : null}

        {inspectNotice ? (
          <p className="lead-monitor__hint" role="status">
            <Text>{inspectNotice}</Text>
          </p>
        ) : null}

        {inspect.errorMessage ? (
          <p className="lead-monitor__error" role="alert">
            <Text>{inspect.errorMessage}</Text>
          </p>
        ) : null}

        {visibleReasons.length > 0 ? (
          <ul className="lead-monitor__reasons" data-testid="lead-monitor-reasons">
            {visibleReasons.map((reason) => {
              const rMeta = LEVEL_META[reason.level];
              return (
                <li
                  key={reason.key}
                  className="lead-monitor__reason-item"
                  data-testid={`lead-monitor-reason-${reason.key}`}
                >
                  <div className="lead-monitor__reason-main">
                    <StatusWord
                      status={{
                        tone: rMeta.tone,
                        mark: `${rMeta.mark} `,
                        word: rMeta.badge,
                      }}
                      offline={offline}
                    />
                    <span className="lead-monitor__reason-text">
                      <Text>{reason.message}</Text>
                    </span>
                  </div>
                  <button
                    type="button"
                    className="lead-monitor__btn lead-monitor__btn--ghost"
                    data-testid={`lead-monitor-ignore-${reason.key}`}
                    disabled={offline || monitorAct.isLoading}
                    onClick={() => void handleIgnore(reason.key)}
                  >
                    忽略
                  </button>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="lead-monitor__empty" data-testid="lead-monitor-no-reasons">
            没有未处理的监控异常
          </p>
        )}

        {draftNudge ? (
          <div className="lead-monitor__draft-box" data-testid="lead-monitor-draft-box">
            <p className="lead-monitor__draft-label">纠偏草稿</p>
            <p className="lead-monitor__draft-text" data-testid="lead-monitor-draft">
              <Text>{draftNudge}</Text>
            </p>
            <button
              type="button"
              className="lead-monitor__btn lead-monitor__btn--primary"
              data-testid="lead-monitor-send-nudge"
              onClick={handleFillDraft}
            >
              发送纠偏
            </button>
          </div>
        ) : null}

        <div className="lead-monitor__controls">
          {!dispatchPaused ? (
            <div className="lead-monitor__pause-row">
              <label className="lead-monitor__check">
                <input
                  type="checkbox"
                  data-testid="lead-monitor-pause-merge"
                  checked={pauseMerge}
                  disabled={offline || monitorAct.isLoading}
                  onChange={(e) => setPauseMerge(e.currentTarget.checked)}
                />
                <span>一并暂停自动合并</span>
              </label>
              <button
                type="button"
                className="lead-monitor__btn lead-monitor__btn--secondary"
                data-testid="lead-monitor-pause"
                disabled={offline || monitorAct.isLoading}
                onClick={() => void handlePause()}
              >
                暂停派单
              </button>
            </div>
          ) : (
            <button
              type="button"
              className="lead-monitor__btn lead-monitor__btn--primary"
              data-testid="lead-monitor-resume"
              disabled={offline || monitorAct.isLoading}
              onClick={() => void handleResume()}
            >
              恢复派单
            </button>
          )}

          <InlineConfirm
            message="确认交接换窗并开启新领队窗口？"
            confirmText="确认交接"
            cancelText="取消"
            disabled={offline || monitorAct.isLoading}
            disabledReason={offline ? '无法连接看板服务，暂不能操作' : undefined}
            onConfirm={handleHandover}
            data-testid="lead-monitor-handover-confirm"
          >
            <button
              type="button"
              className="lead-monitor__btn lead-monitor__btn--secondary"
              data-testid="lead-monitor-handover"
              disabled={offline || monitorAct.isLoading}
            >
              交接换窗
            </button>
          </InlineConfirm>
        </div>

        {handoverNote ? (
          <p
            className={handoverNote.kind === 'error' ? 'lead-monitor__error' : 'lead-monitor__hint'}
            role={handoverNote.kind === 'error' ? 'alert' : 'status'}
            data-testid="lead-monitor-handover-status"
          >
            <Text>{handoverNote.text}</Text>
          </p>
        ) : null}

        {actionError ? (
          <p className="lead-monitor__error" role="alert" data-testid="lead-monitor-error">
            <Text>{actionError}</Text>
          </p>
        ) : null}
      </div>
    </section>
  );
}

export default LeadMonitorCard;
