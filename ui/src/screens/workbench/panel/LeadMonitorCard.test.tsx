// 工作台面板「领队」段的诊断卡（#251）：三档健康、巡检时间与结论、忽略、暂停与恢复派单、交接换窗、发送纠偏。
// 数据都是这里现造的；后台请求桩在 postJSON 上，按次数和入参断言，不靠时间。
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Lead } from '../../../api/types';
import { LeadMonitorCard } from './LeadMonitorCard';

const mocks = vi.hoisted(() => ({
  postJSON: vi.fn(),
  setDraft: vi.fn(),
}));

vi.mock('../../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api/client')>();
  return { ...actual, postJSON: mocks.postJSON };
});

vi.mock('../../../api/drafts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api/drafts')>();
  return { ...actual, setDraft: mocks.setDraft };
});

type Monitor = NonNullable<NonNullable<NonNullable<Lead>['health']>['monitor']>;

function monitor(over: Partial<Monitor> = {}): Monitor {
  return {
    level: 'red',
    reasons: [
      { key: 'ci_stuck', level: 'red', message: 'PR #57 长时间卡住', fingerprint: 'fp-1' },
      { key: 'idle_long', level: 'amber', message: '领队已空闲很久', fingerprint: 'fp-2' },
    ],
    dispatch_paused: false,
    merge_paused: false,
    inspect_status: 'done',
    checked_at: '2026-11-17T15:58:00Z',
    last_inspect_at: '2026-11-17T15:55:00Z',
    inspect_summary: '连续三轮只查看日志，没有推进合入。',
    inspect_reasons: ['日志里重复出现同一条重试记录'],
    draft_nudge: '请优先处理 #41 的 PR #57。',
    ...over,
  };
}

function leadWith(mon: Monitor | undefined): NonNullable<Lead> {
  return {
    pane: 'w1:1',
    name: 'lead-board',
    named: true,
    worker: false,
    role: { kind: 'lead', word: null }, // copy-ok: 接口字段值
    kind: 'claude',
    model: null,
    model_since: '2026-11-17T10:00:00Z',
    title: '',
    brief: '',
    status: 'idle',
    label: '',
    needs_you: false,
    decide: false,
    for_seconds: 0,
    exact: true,
    alert: false,
    asked: false,
    tab_label: null,
    waiting_background: 0,
    activity: null,
    open_asks: 0,
    type: 'lead', // copy-ok: 接口字段值
    group: 'idle',
    health: {
      seat: { state: 'ok' },
      handoff: { age_seconds: null, behind: null, error: null },
      relays: { stopped: 0, issues: [], woken: [] },
      relay_stops: { stopped: [], held: [] },
      watchdog: { state: 'running' },
      questions: { state: 'current', older_than_chat: null },
      requests: null,
      context_used: null,
      problems: [],
      notice: null,
      ...(mon ? { monitor: mon } : {}),
    },
  };
}

function renderCard(mon: Monitor | undefined, props: { offline?: boolean; onFilled?: () => void } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <LeadMonitorCard projectId="w1" pane="w1:1" lead={leadWith(mon)} {...props} />
    </QueryClientProvider>,
  );
}

const byId = (id: string): HTMLElement => screen.getByTestId(id);

beforeEach(() => {
  mocks.postJSON.mockReset();
  mocks.setDraft.mockReset();
});

afterEach(() => cleanup());

describe('LeadMonitorCard：展示', () => {
  it('红档写「需介入」，列出每个未处理异常，并写上次巡检时间、结论和依据', () => {
    renderCard(monitor());
    const card = byId('lead-monitor-card');
    expect(card.getAttribute('data-monitor-level')).toBe('red');
    expect(byId('lead-monitor-level').textContent).toContain('需介入');
    expect(byId('lead-monitor-reason-ci_stuck').textContent).toContain('PR #57 长时间卡住');
    expect(byId('lead-monitor-reason-idle_long').textContent).toContain('领队已空闲很久');
    expect(byId('lead-monitor-inspect-time').textContent).toMatch(/^上次巡检 /);
    expect(byId('lead-monitor-summary').textContent).toContain('没有推进合入');
    expect(byId('lead-monitor-evidence').textContent).toContain('同一条重试记录');
  });

  it('琥珀档写「预警」，正常档写「正常」且没有未处理异常时写明', () => {
    const amber = renderCard(monitor({ level: 'amber', reasons: [{ key: 'k', level: 'amber', message: '有点慢' }] }));
    expect(byId('lead-monitor-level').textContent).toContain('预警');
    amber.unmount();
    renderCard(monitor({ level: 'normal', reasons: [], draft_nudge: null }));
    expect(byId('lead-monitor-level').textContent).toContain('正常');
    expect(byId('lead-monitor-no-reasons')).toBeTruthy();
    expect(screen.queryByTestId('lead-monitor-draft-box')).toBeNull();
  });

  it('从未巡检：写「未巡检过」，不显示结论与依据', () => {
    renderCard(
      monitor({ inspect_status: 'idle', last_inspect_at: null, inspect_summary: null, inspect_reasons: [] }),
    );
    expect(byId('lead-monitor-inspect-time').textContent).toBe('未巡检过');
    expect(screen.queryByTestId('lead-monitor-summary')).toBeNull();
    expect(screen.queryByTestId('lead-monitor-evidence')).toBeNull();
  });

  it('后台字符串里的标记当文字显示，不当标签解析', () => {
    renderCard(
      monitor({ reasons: [{ key: 'x', level: 'red', message: '<img src=x onerror=alert(1)>' }] }),
    );
    expect(byId('lead-monitor-reason-x').querySelector('img')).toBeNull();
    expect(byId('lead-monitor-reason-x').textContent).toContain('<img src=x onerror=alert(1)>');
  });

  it('巡检进行中：按钮停用并写「正在巡检…」', () => {
    renderCard(monitor({ inspect_status: 'running' }));
    const btn = byId('lead-monitor-inspect');
    expect(btn.textContent).toBe('正在巡检…');
    expect(btn.hasAttribute('disabled')).toBe(true);
    expect(byId('lead-monitor-running')).toBeTruthy();
  });

  it('断线时所有会改状态的按钮都停用', () => {
    renderCard(monitor(), { offline: true });
    for (const id of [
      'lead-monitor-inspect',
      'lead-monitor-pause',
      'lead-monitor-handover',
      'lead-monitor-ignore-ci_stuck',
    ]) {
      expect(byId(id).hasAttribute('disabled')).toBe(true);
    }
  });
});

describe('LeadMonitorCard：立即巡检', () => {
  it('点一次就向 /api/lead-inspect 发一次带项目名的请求，成功后进入巡检中', async () => {
    mocks.postJSON.mockResolvedValue({ started: true, inspect_status: 'running' });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-inspect'));
    await waitFor(() => expect(byId('lead-monitor-inspect').textContent).toBe('正在巡检…'));
    expect(mocks.postJSON).toHaveBeenCalledTimes(1);
    expect(mocks.postJSON).toHaveBeenCalledWith('/api/lead-inspect', { project: 'w1' });
  });

  it('后台没有启动巡检时给出原因，按钮仍可再点', async () => {
    mocks.postJSON.mockResolvedValue({ started: false, inspect_status: 'idle' });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-inspect'));
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('未启动巡检'));
    expect(byId('lead-monitor-inspect').hasAttribute('disabled')).toBe(false);
  });
});

describe('LeadMonitorCard：忽略、暂停、恢复', () => {
  it('点「忽略」提交 action=ignore 和这一项的 reason_key，成功后这一项从卡上移除', async () => {
    mocks.postJSON.mockResolvedValue({ ok: true, action: 'ignore', reason_key: 'ci_stuck' });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-ignore-ci_stuck'));
    await waitFor(() => expect(screen.queryByTestId('lead-monitor-reason-ci_stuck')).toBeNull());
    expect(mocks.postJSON).toHaveBeenCalledWith('/api/lead-monitor', {
      project: 'w1',
      action: 'ignore',
      reason_key: 'ci_stuck',
    });
    expect(byId('lead-monitor-reason-idle_long')).toBeTruthy();
    expect(byId('lead-monitor-card').getAttribute('data-monitor-level')).toBe('amber');
  });

  it('后台拒绝忽略时这一项保留并显示后台给的原因', async () => {
    mocks.postJSON.mockResolvedValue({ ok: false, error: '这一项已经不存在' });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-ignore-ci_stuck'));
    await waitFor(() => expect(byId('lead-monitor-error').textContent).toContain('这一项已经不存在'));
    expect(byId('lead-monitor-reason-ci_stuck')).toBeTruthy();
  });

  it('不勾选时「暂停派单」只暂停派单（pause_merge 为 false），成功后按钮换成「恢复派单」', async () => {
    mocks.postJSON.mockResolvedValue({ ok: true, action: 'pause', dispatch_paused: true, merge_paused: false });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-pause'));
    await waitFor(() => expect(screen.queryByTestId('lead-monitor-resume')).not.toBeNull());
    expect(mocks.postJSON).toHaveBeenCalledWith('/api/lead-monitor', {
      project: 'w1',
      action: 'pause',
      pause_merge: false,
    });
    expect(screen.queryByTestId('lead-monitor-pause')).toBeNull();
    expect(byId('lead-monitor-paused').textContent).toBe('已暂停派单');
  });

  it('勾选「一并暂停自动合并」后提交 pause_merge 为 true，状态写明两项都已暂停', async () => {
    mocks.postJSON.mockResolvedValue({ ok: true, action: 'pause', dispatch_paused: true, merge_paused: true });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-pause-merge'));
    fireEvent.click(byId('lead-monitor-pause'));
    await waitFor(() => expect(byId('lead-monitor-paused').textContent).toBe('已暂停派单与自动合并'));
    expect(mocks.postJSON).toHaveBeenCalledWith('/api/lead-monitor', {
      project: 'w1',
      action: 'pause',
      pause_merge: true,
    });
  });

  it('已暂停时只显示「恢复派单」，点后提交 action=resume 并换回「暂停派单」', async () => {
    mocks.postJSON.mockResolvedValue({ ok: true, action: 'resume', dispatch_paused: false, merge_paused: false });
    renderCard(monitor({ dispatch_paused: true, merge_paused: true }));
    expect(screen.queryByTestId('lead-monitor-pause-merge')).toBeNull();
    fireEvent.click(byId('lead-monitor-resume'));
    await waitFor(() => expect(screen.queryByTestId('lead-monitor-pause')).not.toBeNull());
    expect(mocks.postJSON).toHaveBeenCalledWith('/api/lead-monitor', { project: 'w1', action: 'resume' });
    expect(screen.queryByTestId('lead-monitor-paused')).toBeNull();
  });
});

describe('LeadMonitorCard：交接换窗', () => {
  it('点「交接换窗」先要确认，确认前不发请求；确认后提交 action=handover 并写结果', async () => {
    mocks.postJSON.mockResolvedValue({ ok: true, action: 'handover', status: 'queued' });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-handover'));
    expect(mocks.postJSON).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('确认交接'));
    await waitFor(() => expect(byId('lead-monitor-handover-status').textContent).toContain('已发起交接换窗'));
    expect(mocks.postJSON).toHaveBeenCalledTimes(1);
    expect(mocks.postJSON).toHaveBeenCalledWith('/api/lead-monitor', { project: 'w1', action: 'handover' });
  });

  it('取消确认后不发请求', () => {
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-handover'));
    fireEvent.click(screen.getByText('取消'));
    expect(mocks.postJSON).not.toHaveBeenCalled();
  });

  it('后台拒绝时写出原因', async () => {
    mocks.postJSON.mockResolvedValue({ ok: false, error: '领队窗口已不存在' });
    renderCard(monitor());
    fireEvent.click(byId('lead-monitor-handover'));
    fireEvent.click(screen.getByText('确认交接'));
    await waitFor(() => expect(byId('lead-monitor-handover-status').textContent).toContain('领队窗口已不存在'));
  });
});

describe('LeadMonitorCard：发送纠偏', () => {
  it('把纠偏草稿经 setDraft 填进这个窗格的发送框并通知面板，不直接发出', () => {
    const onFilled = vi.fn();
    renderCard(monitor(), { onFilled });
    expect(byId('lead-monitor-draft').textContent).toContain('请优先处理 #41');
    fireEvent.click(byId('lead-monitor-send-nudge'));
    expect(mocks.setDraft).toHaveBeenCalledTimes(1);
    expect(mocks.setDraft).toHaveBeenCalledWith('w1:1', '请优先处理 #41 的 PR #57。');
    expect(onFilled).toHaveBeenCalledTimes(1);
    expect(mocks.postJSON).not.toHaveBeenCalled();
  });

  it('没有纠偏草稿时不显示「发送纠偏」', () => {
    renderCard(monitor({ draft_nudge: '  ' }));
    expect(screen.queryByTestId('lead-monitor-send-nudge')).toBeNull();
  });
});
