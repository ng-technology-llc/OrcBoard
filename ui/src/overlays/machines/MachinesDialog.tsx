/**
 * 「远程机器」弹层（overlays/machines，地址 `#machines`，#2613）
 *
 * 照 board.machines（#2612）逐台一行：机器名、状态、agent 数，报错在行下灰字一行；没有机器时写一句。
 * 文字一律由 machinesModel.ts 给，界面不自己判断在线与否、不自己算数。
 * 每台可展开（#2616）：机器名是展开键，展开后先列归到项目的 agent（名字、项目名，点项目名去项目页），
 * 再列未归属的（标「未归属」，点名字打开详情侧栏，地址 detail=worker:<远程窗格号>，不编码）；
 * offline 的机器列最后连上时的样子，顶上一句「最后连上 <相对时间> 时的情况」。
 * 机器下有「不确定」「未送达」条目时默认展开，在 agent 列表上方逐条画 HeldCard（#2621）。
 * 外框经 ui/Sheet：窄于 1024 从底部升起，≥1024 居中浮卡（同模型用量）；Esc、关闭键、点外面回到原画面。
 * 不变式：没有类型断言（as const 除外）；不直接引用 Radix；不引用别的画面或 app/。
 */

import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { BOARD_QUERY_KEY, useBoard } from '../../api/board';
import { HeldCard } from '../../cards/ask/HeldCard';
import { Text } from '../../parts/Text';
import { Sheet } from '../../ui/Sheet';
import {
  heldOf,
  heldReceiver,
  machineAgentsView,
  machinesView,
  type Machine,
  type MachineAgentsView,
  type MachineProjectLike,
} from './machinesModel';
import './machines.css';

/** 与 app/OverlayHost.tsx 的 OVERLAY_CLOSE_EVENT 同名（弹层不引用 app/） */
const CLOSE_EVENT = 'ab-overlay-close';
const MACHINES_OVERLAY_ID = 'machines';

/** 未归属的远程 agent 打开详情侧栏：叠在首页上（弹层与详情各占一个地址，不叠两层），窗格号不编码 */
function openUnassigned(pane: string): void {
  window.location.hash = `#?detail=worker:${pane}`;
}

function MachineAgents({ view }: { view: MachineAgentsView }) {
  return (
    <div className="machines-agents">
      {view.note !== null ? <p className="machines-agents__note"><Text>{view.note}</Text></p> : null}
      <ul className="machines-agents__list">
        {view.agents.map((a) => (
          <li key={a.pane} className="machines-agent" data-machine-agent={a.pane}>
            {a.mark !== null ? (
              <>
                <button type="button" className="machines-agent__open" onClick={() => openUnassigned(a.pane)}>
                  <Text>{a.name}</Text>
                </button>
                <span className="machines-agent__mark"><Text>{a.mark}</Text></span>
              </>
            ) : (
              <>
                <Text className="machines-agent__name">{a.name}</Text>
                {a.project !== null && a.projectName !== null ? (
                  <a className="machines-agent__project" href={`#${a.project}`}>
                    <Text>{a.projectName}</Text>
                  </a>
                ) : null}
              </>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function MachinesDialog() {
  const { data, isDisconnected } = useBoard();
  const queryClient = useQueryClient();
  const now = Date.now();
  const view = machinesView(data?.board?.machines, now);
  const machines: readonly Machine[] = data?.board?.machines ?? [];
  const projects: readonly MachineProjectLike[] = data?.board?.projects ?? [];
  const [expandedOverrides, setExpandedOverrides] = useState<ReadonlyMap<string, boolean>>(() => new Map());

  function toggle(label: string, currentlyOpen: boolean) {
    setExpandedOverrides((prev) => {
      const next = new Map(prev);
      next.set(label, !currentlyOpen);
      return next;
    });
  }

  function handleOpenChange(open: boolean) {
    if (open) return;
    window.dispatchEvent(new CustomEvent(CLOSE_EVENT, { detail: MACHINES_OVERLAY_ID }));
  }

  return (
    <Sheet open onOpenChange={handleOpenChange} title="远程机器" className="machines-sheet">
      {view.empty !== null ? (
        <p className="machines-empty"><Text>{view.empty}</Text></p>
      ) : (
        <ul className="machines-card machines-list">
          {view.lines.map((line, index) => {
            const machine = machines[index];
            const agents = machine ? machineAgentsView(machine, projects, now) : null;
            const held = machine ? heldOf(machine) : [];
            const hasHeld = held.length > 0;
            const hasAgents = agents !== null && agents.agents.length > 0;
            const expandable = hasAgents || hasHeld;
            const open = expandable && (expandedOverrides.get(line.label) ?? hasHeld);
            return (
            <li key={line.label} className="machines-row" data-machine={line.label} data-machine-state={line.state}>
              <div className="machines-row__name">
                {expandable ? (
                  <button
                    type="button"
                    className="machines-row__toggle"
                    aria-expanded={open}
                    onClick={() => toggle(line.label, open)}
                  >
                    <Text>{line.label}</Text>
                    <span className="machines-row__arrow" aria-hidden="true">{open ? '▾' : '▸'}</span>
                  </button>
                ) : (
                  <Text>{line.label}</Text>
                )}
              </div>
              <div className="machines-row__meta">
                <span className="machines-row__status"><Text>{line.status}</Text></span>
                {line.agents !== null ? <span className="machines-row__agents"><Text>{line.agents}</Text></span> : null}
              </div>
              {line.error ? (
                <p className="machines-row__error">
                  <Text>{line.error}</Text>
                </p>
              ) : null}
              {open ? (
                <>
                  {held.map((item) => (
                    <HeldCard
                      key={item.id}
                      held={item}
                      receiver={heldReceiver(machine, projects, item.pane)}
                      offline={isDisconnected}
                      onDone={() => void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY })}
                    />
                  ))}
                  {hasAgents && agents !== null ? <MachineAgents view={agents} /> : null}
                </>
              ) : null}
            </li>
            );
          })}
        </ul>
      )}
    </Sheet>
  );
}

export default MachinesDialog;
