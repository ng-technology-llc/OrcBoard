// #leads 列表页的领队监控标示（#251）：红、琥珀、正常三档，一句话异常原因，暂停与巡检状态，
// 「正常」只在行尾留一个克制的记号，没有 monitor 字段的老快照照旧。
// 看板数据由 useBoard 桩给，项目都是这里现造的。
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LeadsScreen } from './LeadsScreen';
import { buildLeadList } from './leadRows';

const mocks = vi.hoisted(() => ({ useBoard: vi.fn() }));

vi.mock('../../api/board', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/board')>();
  return { ...actual, useBoard: mocks.useBoard };
});

interface MonitorInit {
  level: 'normal' | 'amber' | 'red';
  reasons?: { key: string; level: 'normal' | 'amber' | 'red'; message: string }[];
  dispatch_paused?: boolean;
  merge_paused?: boolean;
  inspect_status?: 'idle' | 'running' | 'done' | 'failed';
  inspect_summary?: string | null;
}

function project(id: string, mon?: MonitorInit) {
  return {
    id,
    name: id,
    label: id,
    rows: [],
    glance: null,
    all_agents: [],
    lead: {
      pane: `${id}:1`,
      name: `lead-${id}`,
      status: 'idle',
      open_asks: 0,
      health: mon
        ? {
            problems: [],
            monitor: {
              reasons: [],
              dispatch_paused: false,
              merge_paused: false,
              inspect_status: 'idle',
              checked_at: '2026-11-17T15:58:00Z',
              ...mon,
            },
          }
        : { problems: [] },
    },
  };
}

function board(...projects: ReturnType<typeof project>[]) {
  return { data: { board: { projects } }, isDisconnected: false };
}

/** 经 useBoard 桩把看板交给 buildLeadList（桩回的是未定型的值，免得在测试里写类型断言） */
function listOf(...projects: ReturnType<typeof project>[]) {
  mocks.useBoard.mockReturnValue(board(...projects));
  return buildLeadList(mocks.useBoard().data, false);
}

function renderScreen() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <LeadsScreen />
    </QueryClientProvider>,
  );
}

beforeEach(() => mocks.useBoard.mockReset());
afterEach(() => cleanup());

describe('buildLeadList：监控标示的取值', () => {
  it('没有 monitor 字段的领队，monitor 为 null，空闲行照旧', () => {
    const model = listOf(project('a'));
    expect(model.leads[0]?.monitor).toBeNull();
    expect(model.leads[0]?.idle).toBe(true);
  });

  it('红档取同档那一项的话作一句话原因；没有原因时退到巡检结论', () => {
    const withReason = listOf(
      project('a', {
        level: 'red',
        reasons: [
          { key: 'k1', level: 'amber', message: '偏慢' },
          { key: 'k2', level: 'red', message: 'PR #57 长时间卡住' },
        ],
      }),
    );
    expect(withReason.leads[0]?.monitor?.reason).toBe('PR #57 长时间卡住');
    expect(withReason.leads[0]?.monitor?.word).toBe('需介入');

    const noReason = listOf(project('a', { level: 'red', inspect_summary: '连续三轮没有推进' }));
    expect(noReason.leads[0]?.monitor?.reason).toBe('连续三轮没有推进');
  });

  it('有监控告警的行不算空闲；只是正常的行仍算空闲', () => {
    const model = listOf(
      project('red', { level: 'red', reasons: [{ key: 'k', level: 'red', message: 'x' }] }),
      project('paused', { level: 'normal', dispatch_paused: true }),
      project('calm', { level: 'normal' }),
    );
    const byId = Object.fromEntries(model.leads.map((r) => [r.id, r]));
    expect(byId.red?.idle).toBe(false);
    expect(byId.paused?.idle).toBe(false);
    expect(byId.calm?.idle).toBe(true);
  });
});

describe('LeadsScreen：每行的健康标示', () => {
  it('红行显示「需介入」和一句话原因，琥珀行显示「预警」', () => {
    mocks.useBoard.mockReturnValue(
      board(
        project('rr', { level: 'red', reasons: [{ key: 'k', level: 'red', message: 'PR #57 长时间卡住' }] }),
        project('aa', { level: 'amber', reasons: [{ key: 'k', level: 'amber', message: '领队空闲很久' }] }),
      ),
    );
    renderScreen();
    const red = screen.getByTestId('lead-monitor-rr');
    expect(red.getAttribute('data-monitor-level')).toBe('red');
    expect(red.textContent).toContain('需介入');
    expect(red.textContent).toContain('PR #57 长时间卡住');
    const amber = screen.getByTestId('lead-monitor-aa');
    expect(amber.getAttribute('data-monitor-level')).toBe('amber');
    expect(amber.textContent).toContain('预警');
    expect(amber.textContent).toContain('领队空闲很久');
  });

  it('暂停派单与巡检中写在行内；同时暂停合并时写明两项', () => {
    mocks.useBoard.mockReturnValue(
      board(
        project('pp', { level: 'amber', dispatch_paused: true, merge_paused: true, inspect_status: 'running' }),
      ),
    );
    renderScreen();
    const text = screen.getByTestId('lead-monitor-pp').textContent ?? '';
    expect(text).toContain('已暂停派单与自动合并');
    expect(text).toContain('正在巡检…');
  });

  it('正常行只在行尾留一个「正常」记号，不写原因，也不占第二行', () => {
    mocks.useBoard.mockReturnValue(board(project('nn', { level: 'normal' })));
    renderScreen();
    const mark = screen.getByTestId('lead-monitor-nn');
    expect(mark.getAttribute('data-monitor-level')).toBe('normal');
    expect(mark.textContent).toContain('正常');
    expect(mark.closest('.group-row__end')).not.toBeNull();
    expect(mark.closest('.group-row__sub')).toBeNull();
  });

  it('老快照没有 monitor 字段：不出现任何监控标示', () => {
    mocks.useBoard.mockReturnValue(board(project('oo')));
    renderScreen();
    expect(screen.queryByTestId('lead-monitor-oo')).toBeNull();
    expect(screen.getByText('空闲')).toBeTruthy();
  });

  it('后台给的原因里的标记当文字显示', () => {
    mocks.useBoard.mockReturnValue(
      board(project('xx', { level: 'red', reasons: [{ key: 'k', level: 'red', message: '<b>粗体</b>' }] })),
    );
    renderScreen();
    const row = screen.getByTestId('lead-monitor-xx');
    expect(row.querySelector('b')).toBeNull();
    expect(row.textContent).toContain('<b>粗体</b>');
  });
});
