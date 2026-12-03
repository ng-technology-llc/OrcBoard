/**
 * 「在做什么」：一个窗格（领队或工人）此刻在做的工具步骤，只读，不放输入框（#1643，原 ≥2880 停靠栏 #1418）。
 * 面板「领队」段（screens/workbench/dock/LeadTerminal 选好是领队还是点开的工人）和工人详情侧栏（终端实况上面）共用这一份。
 *
 * 数据：/api/peek 的 steps（转录里的工具调用，后台按 tool_use_id 合成）、source、revision。
 * 最上面是进行中的那条（摘要、用时；是命令时再带屏幕输出的末尾，不超过 8 行），下面是最近完成的不超过 10 条。
 * 读屏幕只在有进行中的命令（Bash），或转录读不到、agent 没有转录解析器（source 为 screen）时才发；其余时候只读转录。
 * 不变式：除 as const 外没有类型断言；后台字符串经 parts/Text，只有命令和路径（摘要）原样放进 code，不加中英文间隔。
 */

import { useEffect, useMemo, useState, type JSX } from 'react';
import type { ApiPeek } from '../../api/gen/endpoints/peek';
import { usePeek } from '../../api/peek';
import { Text } from '../../parts/Text';
import { formatSpan, terminalTail, toolLabel } from '../../parts/worker-row/format';
import './doing.css';

export interface DoingPaneProps {
  /** 要看的窗格；空串时只写 noPaneNote */
  pane: string;
  /** 标题：「领队在做什么」或「<工人名> 在做什么」 */
  title: string;
  /** 这个窗格的状态：工作中时转录 2 秒读一次，否则 30 秒 */
  status?: string | null;
  /** 没有窗格时写的一句 */
  noPaneNote: string;
  /** 根节点的 test-id：面板里是 lead-terminal（沿用停靠栏的），详情侧栏里是 detail-doing */
  testId?: string;
}

type Step = ApiPeek['steps'][number];

/** 进行中那条下面的输出末尾最多几行 */
const OUTPUT_LINES = 8;
/** 最近完成的最多列几条 */
const RECENT_LIMIT = 10;

const SCREEN_NOTE = '读的是终端画面';

/** 每秒取一次当前时刻，只用来刷新用时和「N 分钟前」。 */
function useNow(): number {
  const [now, setNow] = useState<number>(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

/** 距今多久：不满 1 分钟写秒，不满 1 小时写分钟，其余写小时。 */
function agoText(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s} 秒前`;
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  return `${Math.floor(s / 3600)} 小时前`;
}

function lastLines(text: string, n: number): string {
  return text
    .split(/\r?\n/)
    .filter((line) => line.trim() !== '')
    .slice(-n)
    .join('\n');
}

const MARKS: Readonly<Record<Step['status'], string>> = { running: '●', done: '✓', failed: '✕' };

function StepLine({ step }: { step: Step }): JSX.Element {
  // 命令和路径要原样显示（spaceText 自己写明不用在 code、pre 里），所以不经 Text
  const shown = step.summary;
  return (
    <li className={`wk-dock-step is-${step.status}`} data-testid="dock-step" data-status={step.status}>
      <span className="wk-dock-mark" aria-hidden="true">{MARKS[step.status]}</span>
      <Text className="wk-dock-tool">{toolLabel(step.tool)}</Text>
      {shown !== '' ? <code className="wk-dock-summary">{shown}</code> : null}
      <span className="wk-dock-took">{step.status === 'failed' ? `失败 · ${formatSpan(step.duration_s)}` : formatSpan(step.duration_s)}</span>
    </li>
  );
}

export function DoingPane({ pane, title, status, noPaneNote, testId = 'lead-terminal' }: DoingPaneProps): JSX.Element {
  const now = useNow();

  // 第一路：只读转录（screen=0）。工作中或有进行中的步骤时 2 秒一次，否则 30 秒一次。
  const [fast, setFast] = useState<boolean>(false);
  const transcript = usePeek(pane, status === 'working' || fast ? '2s' : '30s', { screen: 0, enabled: pane !== '' });
  const steps = useMemo(() => transcript.data?.steps ?? [], [transcript.data?.steps]);
  const source = transcript.data?.source;
  // 同时有几条进行中的（并行调用）：命令优先放最上面，别的进行中的不再混进「最近」
  const runningAll = steps.filter((s) => s.status === 'running');
  const runningStep = [...runningAll].reverse().find((s) => s.tool === 'Bash') ?? runningAll[runningAll.length - 1];
  const hasRunning = runningStep !== undefined;
  useEffect(() => setFast(hasRunning), [hasRunning]);

  // 第二路：读屏幕。只有进行中的是命令（Bash），或转录读不到时才读。
  const needsScreen = pane !== '' && (source === 'screen' || runningStep?.tool === 'Bash');
  const screen = usePeek(pane, '2s', { screen: 1, enabled: needsScreen });

  // 最近的不超过 10 条，新的在上；进行中的那条单独放在最上面
  const recent = steps.filter((s) => s.status !== 'running').slice(-RECENT_LIMIT).reverse();

  if (pane === '') {
    return (
      <section className="wk-dock" data-testid={testId} aria-label={title}>
        <h2 className="wk-dock-title">{title}</h2>
        <p className="wk-dock-note">{noPaneNote}</p>
      </section>
    );
  }

  const failed = transcript.isError;
  const loaded = transcript.data !== undefined;
  const screenText = screen.data?.text ?? '';

  let body: JSX.Element;
  if (!loaded) {
    body = <p className={failed ? 'wk-dock-note is-stale' : 'wk-dock-note'}>{failed ? '无法读取' : '读取中…'}</p>;
  } else if (source === 'screen') {
    body = (
      <>
        <p className="wk-dock-note" data-testid="dock-source-note">{SCREEN_NOTE}</p>
        <pre className="wk-dock-text">{terminalTail(screenText) || '（屏幕为空）'}</pre>
      </>
    );
  } else {
    const lastStep = steps[steps.length - 1];
    const sinceFetch = transcript.dataUpdatedAt > 0 ? Math.max(0, (now - transcript.dataUpdatedAt) / 1000) : 0;
    const lastAt = lastStep ? Date.parse(lastStep.ended_at ?? lastStep.started_at) : Number.NaN;
    const runningShown = runningStep?.summary ?? '';
    body = (
      <>
        {runningStep ? (
          <div className="wk-dock-running" data-testid="dock-running">
            <p className="wk-dock-now">
              <span className="wk-dock-mark" aria-hidden="true">{MARKS.running}</span>
              <Text className="wk-dock-tool">{toolLabel(runningStep.tool)}</Text>
              {runningShown !== '' ? <code className="wk-dock-summary">{runningShown}</code> : null}
              <span className="wk-dock-took">{formatSpan(runningStep.duration_s + sinceFetch)}</span>
            </p>
            {runningStep.tool === 'Bash' && screenText !== '' ? (
              <pre className="wk-dock-text" data-testid="dock-running-output">{lastLines(screenText, OUTPUT_LINES)}</pre>
            ) : null}
          </div>
        ) : (
          <p className="wk-dock-note" data-testid="dock-idle">
            {Number.isNaN(lastAt) ? '空闲 · 暂无工具调用' : `空闲 · 最后一步 ${agoText((now - lastAt) / 1000)}`}
          </p>
        )}
        {recent.length > 0 ? (
          <ul className="wk-dock-steps">
            {recent.map((step) => (
              <StepLine key={step.id} step={step} />
            ))}
          </ul>
        ) : null}
      </>
    );
  }

  return (
    <section className="wk-dock" data-testid={testId} data-revision={transcript.data?.revision} aria-label={title}>
      <h2 className="wk-dock-title">{title}</h2>
      {failed && loaded ? <p className="wk-dock-note is-stale">无法读取，以下为上一次读到的内容</p> : null}
      {body}
    </section>
  );
}

export default DoingPane;
