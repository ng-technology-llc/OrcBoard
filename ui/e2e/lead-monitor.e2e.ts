// 领队监控（#251）：#leads 列表的三档健康标示、工作台页头与面板「领队」段的诊断卡，
// 立即巡检、发送纠偏、交接换窗、暂停与恢复派单、忽略全部走一遍。电脑宽屏（chrome）和手机 390（webkit-390）都跑。
// 看板数据取自契约里的合格样例，再把 w-1 领队的 monitor 换成这里要的；后台回包由假后台的默认回复给。
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import type { Page } from '@playwright/test';
import type { Board } from '../src/api/types';
import { REPO_ROOT } from './support/contract-ajv';
import { expect, gotoReady, test } from './support/fixtures';
import { withProject } from './support/scenario';

type Monitor = NonNullable<NonNullable<NonNullable<NonNullable<Board['board']>['projects'][number]['lead']>['health']>['monitor']>;

const EXAMPLES = JSON.parse(readFileSync(join(REPO_ROOT, 'docs/contract/examples/board.json'), 'utf8'));
const BASE: Board = EXAMPLES.valid[0].value;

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
    draft_nudge: '请优先处理 #101，不要继续重试无果的操作。',
    ...over,
  };
}

function boardWith(mon: Monitor | undefined): Board {
  const lead = BASE.board?.projects[0]?.lead;
  if (!lead) throw new Error('契约样例里 w-1 没有领队');
  const health = { ...lead.health };
  delete health.monitor;
  return withProject(BASE, {
    id: 'w-1',
    lead: { ...lead, health: { ...health, ...(mon ? { monitor: mon } : {}) } },
  });
}

const isPhone = (page: Page): boolean => (page.viewportSize()?.width ?? 1440) < 768;

/** 打开工作台并切到面板的「领队」段（宽屏点页头的健康标示，手机点页头的面板按钮再切段） */
async function openLeadSegment(page: Page): Promise<void> {
  await gotoReady(page, '/#leads/w-1');
  if (isPhone(page)) {
    await page.getByRole('button', { name: '工人和需求' }).click();
    await page.getByRole('tab', { name: '领队' }).click();
  } else {
    await page.getByTestId('wb-monitor-open').click();
  }
  await expect(page.getByTestId('lead-monitor-card')).toBeVisible();
}

test.describe('#leads 列表', () => {
  test('红行写「需介入」和一句话原因，异常行与正常行可分辨', async ({ page, mockBoard }) => {
    await mockBoard(boardWith(monitor()));
    await gotoReady(page, '/#leads');
    const row = page.getByTestId('lead-monitor-w-1');
    await expect(row).toBeVisible();
    await expect(row).toHaveAttribute('data-monitor-level', 'red');
    await expect(row).toContainText('需介入');
    await expect(row).toContainText('PR #57 长时间卡住');
  });

  test('正常行只留一个克制的「正常」记号，不写原因', async ({ page, mockBoard }) => {
    await mockBoard(boardWith(monitor({ level: 'normal', reasons: [], draft_nudge: null })));
    await gotoReady(page, '/#leads');
    const row = page.getByTestId('lead-monitor-w-1');
    await expect(row).toHaveAttribute('data-monitor-level', 'normal');
    await expect(row).toContainText('正常');
    await expect(row).not.toContainText('需介入');
  });

  test('老快照没有 monitor 字段时列表照旧、没有任何监控标示', async ({ page, mockBoard }) => {
    await mockBoard(boardWith(undefined));
    await gotoReady(page, '/#leads');
    await expect(page.locator('[data-lead-pick="w-1"]')).toBeVisible();
    await expect(page.getByTestId('lead-monitor-w-1')).toHaveCount(0);
  });
});

test.describe('工作台诊断卡', () => {
  test('页头写健康档位，面板里列出异常、巡检时间与结论', async ({ page, mockBoard }) => {
    await mockBoard(boardWith(monitor()));
    await openLeadSegment(page);
    const card = page.getByTestId('lead-monitor-card');
    await expect(card).toHaveAttribute('data-monitor-level', 'red');
    await expect(page.getByTestId('lead-monitor-level')).toContainText('需介入');
    await expect(page.getByTestId('lead-monitor-reason-ci_stuck')).toContainText('PR #57 长时间卡住');
    await expect(page.getByTestId('lead-monitor-inspect-time')).toContainText('上次巡检');
    await expect(page.getByTestId('lead-monitor-summary')).toContainText('没有推进合入');
    await expect(page.getByTestId('lead-monitor-evidence')).toContainText('同一条重试记录');
  });

  test('「立即巡检」向后台发一次带项目名的请求，之后按钮写「正在巡检…」', async ({ page, mockBoard }) => {
    const backend = await mockBoard(boardWith(monitor()));
    await openLeadSegment(page);
    const button = page.getByTestId('lead-monitor-inspect');
    await button.click();
    await expect(button).toHaveText('正在巡检…');
    await expect(button).toBeDisabled();
    backend.assertPost('/api/lead-inspect', { project: 'w-1' }, 1);
  });

  test('「发送纠偏」把草稿填进发送框、不直接发出', async ({ page, mockBoard }) => {
    const backend = await mockBoard(boardWith(monitor()));
    await openLeadSegment(page);
    await page.getByTestId('lead-monitor-send-nudge').click();
    const compose = page.locator('#lead-compose, #wb-compose-box').first();
    await expect(compose).toHaveValue('请优先处理 #101，不要继续重试无果的操作。');
    expect(backend.findRequests('/api/lead-monitor', 'POST')).toHaveLength(0);
    expect(backend.findRequests('/api/lead-inspect', 'POST')).toHaveLength(0);
  });

  test('「忽略」提交该项的 reason_key，这一项随即从卡上消失、档位降到剩下的最高档', async ({ page, mockBoard }) => {
    const backend = await mockBoard(boardWith(monitor()));
    await openLeadSegment(page);
    await page.getByTestId('lead-monitor-ignore-ci_stuck').click();
    await expect(page.getByTestId('lead-monitor-reason-ci_stuck')).toHaveCount(0);
    await expect(page.getByTestId('lead-monitor-card')).toHaveAttribute('data-monitor-level', 'amber');
    backend.assertPost('/api/lead-monitor', { project: 'w-1', action: 'ignore', reason_key: 'ci_stuck' }, 1);
  });

  test('「暂停派单」不勾选只暂停派单，之后换成「恢复派单」，点后换回', async ({ page, mockBoard }) => {
    const backend = await mockBoard(boardWith(monitor()));
    await openLeadSegment(page);
    await page.getByTestId('lead-monitor-pause').click();
    await expect(page.getByTestId('lead-monitor-paused')).toHaveText('已暂停派单');
    await expect(page.getByTestId('lead-monitor-pause')).toHaveCount(0);
    expect(backend.findRequests('/api/lead-monitor', 'POST').at(-1)?.body).toEqual({
      project: 'w-1',
      action: 'pause',
      pause_merge: false,
    });

    await page.getByTestId('lead-monitor-resume').click();
    await expect(page.getByTestId('lead-monitor-pause')).toBeVisible();
    await expect(page.getByTestId('lead-monitor-paused')).toHaveCount(0);
    expect(backend.findRequests('/api/lead-monitor', 'POST').at(-1)?.body).toEqual({
      project: 'w-1',
      action: 'resume',
    });
  });

  test('勾选「一并暂停自动合并」后提交 pause_merge，状态写明两项都已暂停', async ({ page, mockBoard }) => {
    const backend = await mockBoard(boardWith(monitor()));
    await openLeadSegment(page);
    await page.getByTestId('lead-monitor-pause-merge').check();
    await page.getByTestId('lead-monitor-pause').click();
    await expect(page.getByTestId('lead-monitor-paused')).toHaveText('已暂停派单与自动合并');
    backend.assertPost('/api/lead-monitor', { project: 'w-1', action: 'pause', pause_merge: true }, 1);
  });

  test('「交接换窗」要先确认；确认后提交 handover 并写出进度结果', async ({ page, mockBoard }) => {
    const backend = await mockBoard(boardWith(monitor()));
    await openLeadSegment(page);
    await page.getByTestId('lead-monitor-handover').click();
    const confirm = page.getByRole('button', { name: '确认交接' });
    await expect(confirm).toBeVisible();
    expect(backend.findRequests('/api/lead-monitor', 'POST')).toHaveLength(0);
    await confirm.click();
    await expect(page.getByTestId('lead-monitor-handover-status')).toContainText('已发起交接换窗');
    backend.assertPost('/api/lead-monitor', { project: 'w-1', action: 'handover' }, 1);
  });
});
