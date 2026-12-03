/**
 * 详情侧栏（工人或事项）：终端在前，状态行在上，概括折起，回复框在底下。
 *
 * 位置用面板部件 ui/Sheet（#1663，方案 #1621 第 2 节「浮层」）：窄于 1024 从底部升起，
 * ≥1024 是右侧浮起的白卡（360–400 宽，盖在内容上、带遮罩）。详情从任何画面都能打开，不和内容并排。
 * 对话框语义、Esc 关闭（只关最上面一层）、焦点进出、关闭键都由面板负责。
 * 不变式：没有类型断言（as const 除外）。画面不引用别的画面。
 */

import type { ReactElement } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { focusAction } from '../../actions/focus';
import { useAction } from '../../actions/useAction';
import { BOARD_QUERY_KEY } from '../../api/board';
import type { Agent, Board, Row } from '../../api/types';
import { HeldCard } from '../../cards/ask/HeldCard';
import type { AgentRole } from '../../model/agents';
import { clock } from '../../model/time';
import { getStatusDescriptor, type StatusDescriptor } from '../../model/status';
import { Text } from '../../parts/Text';
import { ModelName, RoleTag, machineTagRowOf, type MachineTagRow } from '../../parts/tags';
import { liveLineOf, workerDescriptor } from '../../parts/worker-row/format';
import type { WorkerRowAgent } from '../../parts/worker-row/types';
import { Sheet, sheetPlacement, type SheetPlacement } from '../../ui/Sheet';
import { useWidth } from '../../ui/useWidth';
import { ReplyBox } from './ReplyBox';
import { RemoteDialog } from './RemoteDialog';
import { remoteHeldFor } from './remoteHeld';
import { StatusLine } from './StatusLine';
import { SummaryFold } from './SummaryFold';
import { TaskActions } from './TaskActions';
import { TerminalPane } from './TerminalPane';
import { DoingPane } from './DoingPane';
import { findTask, findWorker, type DetailTarget } from './target';
import './detail.css';

/**
 * 位置规则（#1663）：窄于 1024 底部面板，其余右侧浮卡；详情从不和内容并排。
 * 原来的整页（<768）、竖屏底部升起、600 宽贴右，1920 起贴进工人栏、≥2880 停靠第五栏，都换成这两种。
 */
export function placementFor(width: number): SheetPlacement {
  return sheetPlacement(width, false);
}

export interface DetailSheetProps {
  target: DetailTarget;
  board: Board | undefined;
  /** 看板断线：动作全部停用，回复框也停用 */
  offline?: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 从「完整简报」打开时给出，左上角写「‹ 返回」 */
  onBack?: () => void;
}

/** 看板里的角色写法转成角色标签用的 AgentRole；没有种类的角色视为空。 */
function roleOf(agent: Agent): AgentRole | null {
  const kind = agent.role?.kind;
  if (!kind) return null;
  return { kind, word: agent.role?.word ?? null };
}

/**
 * 额度用完的工人：琥珀 ▲ 记号，写恢复的时刻；没有恢复时刻只写「额度用完」。
 * 不是额度的工人返回 null，照常用工人一行的状态词。
 */
function quotaDescriptor(agent: Agent): StatusDescriptor | null {
  if (agent.anomaly_kind !== 'quota' && agent.quota == null) return null;
  const resetAt = agent.quota?.reset_at ?? null;
  const when = resetAt == null ? '' : ` · ${clock(resetAt)} 恢复`;
  return { tone: 'amber', mark: '▲', word: `额度用完${when}` };
}

/** 把事项下挂的工人（Agent 子集）转成工人一行的入参，只取读得到的字段。 */
function asWorkerRowAgent(agent: Agent): WorkerRowAgent {
  const role = roleOf(agent);
  return {
    pane: agent.pane,
    name: agent.name,
    status: agent.status,
    anomaly: agent.anomaly ?? null,
    brief: agent.brief,
    worker_issue: agent.worker_issue ?? null,
    role,
    model: agent.model,
    harness: agent.harness ?? null,
    cross: agent.cross ?? null,
    for_seconds: agent.for_seconds,
    exact: agent.exact,
    activity: agent.activity,
  };
}

/** 事项下挂的工人条目：有窗格的才能打开终端、回复。 */
interface Participant {
  pane: string;
  name: string;
  role: AgentRole | null;
  model: string | null;
}

interface Resolved {
  title: string;
  descriptor: StatusDescriptor;
  forSeconds: number | null;
  /** 时长起点是否精确（#2656） */
  exact: boolean | null;
  issue: number | null;
  step: string | null;
  /** 终端与回复对着的窗格：工人自己，或事项的第一个工人 */
  pane: string | null;
  name: string | null;
  ws: string;
  /** 事项才有：编号，用于标记完成等动作 */
  task: { id: string; title: string } | null;
  participants: Participant[];
  /** 工人详情才有：这位工人的状态，给「在做什么」定读转录的快慢（#1643） */
  workerStatus: string | null;
  /**
   * 远程 agent（行的 remote 为真，#2616）：顶部带机器名标签，#2619 起显示同样的发话框并就地画不确定/未送达卡，
   * 仍不给「打开终端」和回复概括。事项按它对着的窗格（第一个工人）判断；本机为 null。
   */
  remote: MachineTagRow | null;
  /** 远程行带屏幕选项对话框（#2618、#2620）：仅来自后台行，不在页面解析屏幕 */
  dialog: Agent['dialog'];
}

function participantsOf(row: Row): Participant[] {
  const out: Participant[] = [];
  for (const entry of row.agents) {
    if (typeof entry === 'string') continue;
    out.push({ pane: entry.pane, name: entry.name, role: roleEntryOf(entry.role), model: entry.model ?? null });
  }
  return out;
}

/** 事项下挂的工人条目里的角色（结构和 Agent.role 一样，只是没有完整类型）。 */
function roleEntryOf(role: { kind?: string; word?: string } | string | null | undefined): AgentRole | null {
  if (typeof role !== 'object' || role === null || !role.kind) return null;
  if (role.kind !== 'lead' && role.kind !== 'worker' && role.kind !== 'reviewer') return null; // copy-ok: 内部角色判断
  return { kind: role.kind, word: role.word ?? null };
}

/**
 * 窗格是不是远程机器上的（#2616）：事项下挂的工人条目不带 remote 键，按机器的 assigned、agents 认一遍。
 * 本机窗格返回 null。
 */
function remoteOnMachine(board: Board | undefined, pane: string): MachineTagRow | null {
  for (const machine of board?.board?.machines ?? []) {
    const onMachine =
      (machine.assigned ?? []).some((a) => a.pane === pane) || (machine.agents ?? []).some((a) => a.pane === pane);
    if (onMachine) {
      return {
        remote: true,
        machine: machine.label,
        machine_offline: machine.state === 'offline',
        machine_last_ok_at: machine.last_ok_at,
      };
    }
  }
  return null;
}

/**
 * 窗格是不是远程 agent 的（#2616）：先回看板找它的工人行（项目的 all_agents、未归属的 machines[*].agents），
 * 行里 remote 为真就用那一行；找不到或没带 remote 键时再按机器的 assigned、agents 认一遍。
 */
function remoteOfPane(board: Board | undefined, pane: string): MachineTagRow | null {
  return machineTagRowOf(findWorker(board, pane)?.agent) ?? remoteOnMachine(board, pane);
}

function resolveTarget(target: DetailTarget, board: Board | undefined): Resolved | null {
  if (target.kind === 'task') {
    const found = findTask(board, target.id);
    if (!found) return null;
    const { row, ws } = found;
    const participants = participantsOf(row);
    const first = participants.find((p) => p.pane !== '') ?? null;
    const remote = first ? remoteOfPane(board, first.pane) : null;
    const firstWorker = remote && first ? findWorker(board, first.pane)?.agent : undefined;
    return {
      title: row.title,
      descriptor: getStatusDescriptor(row.stage),
      forSeconds: row.for_seconds,
      exact: row.exact,
      issue: row.number ?? null,
      step: null,
      pane: first ? first.pane : null,
      name: first ? first.name : null,
      ws,
      task: { id: row.id, title: row.title },
      participants,
      workerStatus: null,
      remote,
      dialog: firstWorker?.dialog ?? null,
    };
  }
  const found = findWorker(board, target.pane);
  if (!found) return null;
  const agent = found.agent;
  const rowAgent = asWorkerRowAgent(agent);
  const live = liveLineOf(rowAgent);
  const remote = machineTagRowOf(agent) ?? remoteOnMachine(board, agent.pane);
  return {
    title: agent.brief || agent.title || agent.name,
    descriptor: quotaDescriptor(agent) ?? workerDescriptor(rowAgent),
    forSeconds: agent.for_seconds,
    exact: agent.exact,
    issue: agent.worker_issue ?? null,
    step: live ? live.text : null,
    pane: agent.pane,
    name: agent.name,
    ws: found.ws,
    task: null,
    participants: [],
    workerStatus: agent.status ?? '',
    remote,
    dialog: remote ? (agent.dialog ?? null) : null,
  };
}

function Participants({ list }: { list: Participant[] }): ReactElement | null {
  if (list.length === 0) return null;
  return (
    <ul className="detail-people" aria-label="参与的工人">
      {list.map((p) => (
        <li key={p.pane} className="detail-people__item">
          <Text className="detail-people__name">{p.name}</Text>
          <RoleTag role={p.role} name={p.name} />
          <ModelName model={p.model} />
        </li>
      ))}
    </ul>
  );
}

/** 工人详情里「在做什么」那一段的标题 */
function doingTitle(name: string | null): string {
  return `${name ?? ''} 在做什么`; // copy-ok: 标题照单子 #1418、#1643 的原话
}

export function DetailSheet({
  target,
  board,
  offline = false,
  open,
  onOpenChange,
  onBack,
}: DetailSheetProps): ReactElement {
  const queryClient = useQueryClient();
  const width = useWidth();
  const resolved = resolveTarget(target, board);
  const openTerminal = useAction(focusAction, { isOffline: offline });

  const headTitle = resolved ? resolved.title : '找不到这一项';
  const heldItems = resolved?.remote && resolved.pane ? remoteHeldFor(board, resolved.pane) : [];
  const unavailable =
    resolved?.remote?.machine_offline && resolved.remote.machine
      ? `${resolved.remote.machine} 现在连不上，发不了。` // copy-ok: 单子「要做的」原文（#2619）
      : undefined;

  return (
    <Sheet open={open} onOpenChange={onOpenChange} title={headTitle} className="detail-sheet">
      <div className="detail-sheet__body">
        {onBack ? (
          <button type="button" className="detail-sheet__back" data-testid="detail-back" onClick={onBack}>
            ‹ 返回
          </button>
        ) : null}
        {resolved ? (
          <>
            <StatusLine
              descriptor={resolved.descriptor}
              forSeconds={resolved.forSeconds}
              exact={resolved.exact}
              issue={resolved.issue}
              step={resolved.step}
              machine={resolved.remote}
            />
            {/* 工人详情：终端实况上面先写「在做什么」（原 ≥2880 停靠栏的工人模式，同一部件，#1643） */}
            {resolved.pane && resolved.workerStatus !== null ? (
              <DoingPane
                pane={resolved.pane}
                title={doingTitle(resolved.name)}
                status={resolved.workerStatus}
                noPaneNote="这位工人没有窗格"
                testId="detail-doing"
              />
            ) : null}
            {resolved.pane && resolved.remote && resolved.dialog ? (
              <RemoteDialog
                pane={resolved.pane}
                dialog={resolved.dialog}
                offline={offline}
                unavailable={unavailable}
              />
            ) : null}
            {resolved.pane ? <TerminalPane pane={resolved.pane} /> : null}
            {resolved.pane && !resolved.remote && width.tier !== 'phone' ? (
              <button
                type="button"
                className="btn detail-sheet__term-open"
                data-act="open-terminal"
                disabled={openTerminal.disabled || openTerminal.isLoading}
                onClick={() => {
                  if (resolved.pane) void openTerminal.run({ pane: resolved.pane });
                }}
              >
                打开终端
              </button>
            ) : null}
            {/* 未归属的远程 agent 没有项目 id（ws 为空），不给要项目 id 的任务类按钮 */}
            {resolved.task && resolved.ws ? (
              <TaskActions
                ws={resolved.ws}
                id={resolved.task.id}
                title={resolved.task.title}
                offline={offline}
              />
            ) : null}
            <Participants list={resolved.participants} />
            {/* 回复概括只认本机窗格号：远程 agent 不给；发话框对本机和远程都显示，远程话不确定或未送达时就地画卡（#2619） */}
            {resolved.pane && !resolved.remote ? <SummaryFold pane={resolved.pane} live={open} /> : null}
            {resolved.pane && resolved.name ? (
              <ReplyBox pane={resolved.pane} name={resolved.name} offline={offline} unavailable={unavailable} />
            ) : null}
            {heldItems.map((item) => (
              <HeldCard
                key={item.id}
                held={item}
                receiver={resolved.name ?? undefined}
                offline={offline}
                onDone={() => void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY })}
              />
            ))}
          </>
        ) : (
          <p className="detail-sheet__missing">找不到这一项，可能已经结束或被移走了。</p>
        )}
      </div>
    </Sheet>
  );
}
