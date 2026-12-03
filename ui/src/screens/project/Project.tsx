/**
 * 项目页根：页头（项目名、没有 GitHub 仓库的提示、有领队时的领队页签），下面按顺序挂各块。
 * 各块放在本目录的子目录里（`<子目录>/index.tsx` 默认导出 `Block({ ws, disabled })`），
 * 用 import.meta.glob 挂载；没有默认导出的子目录不挂。
 * 页底两项（#1657）：项目排序、看板整理的事（老账本「不算」、任务清单）各收进一个默认折起的入口，
 * 展开状态按项目记住；点开后块本身照旧。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { ComponentType, JSX } from 'react';
import { useBoard } from '../../api/board';
import { isRow } from '../../model/rows';
import { useFold } from '../../parts/list';
import { usePageHash } from '../../ui/pageHash';
import { Head } from './Head';
import { Ledger } from './Ledger';
import { ledgerRowOf, parseProjectPath } from './route';

export interface BlockProps {
  ws: string;
  disabled?: boolean;
}

type BlockComponent = ComponentType<BlockProps>;

const BLOCK_MODULES: Record<string, unknown> = import.meta.glob('./*/index.tsx', {
  eager: true,
});

/**
 * 块的排列顺序（#1535、#1657）：需求 → 工单进度 → 未建工单 → 领队一句 → 工人 → 页底两项（项目排序、看板整理的事）。
 * 需求排在待你处理之前（B-project-412、B-project-317）；手机上需求也在工单进度上面（B-project-336）。
 */
const BLOCK_ORDER: readonly string[] = ['requests', 'columns', 'tags', 'workers', 'order', 'actions'];

/** 收进页底折叠入口的块和入口上的字（#1657） */
const FOOT_FOLDS: Readonly<Record<string, string>> = {
  order: '项目排序',
  actions: '看板整理的事',
};

/** 排名小于它的块挂在工单进度上面，其余挂在下面；只有「需求」排在工单进度前（#1535） */
const LEDGER_RANK = 1;

function isBlockComponent(value: unknown): value is BlockComponent {
  return typeof value === 'function';
}

function blockOf(mod: unknown): BlockComponent | null {
  if (typeof mod !== 'object' || mod === null || !('default' in mod)) return null;
  return isBlockComponent(mod.default) ? mod.default : null;
}

function slotOf(path: string): string {
  return path.split('/')[1] ?? '';
}

function rankOf(slot: string): number {
  const index = BLOCK_ORDER.indexOf(slot);
  return index === -1 ? BLOCK_ORDER.length : index;
}

interface MountedBlock {
  slot: string;
  Block: BlockComponent;
}

export const PROJECT_BLOCKS: readonly MountedBlock[] = Object.keys(BLOCK_MODULES)
  .flatMap((path): MountedBlock[] => {
    const Block = blockOf(BLOCK_MODULES[path]);
    return Block ? [{ slot: slotOf(path), Block }] : [];
  })
  .sort((a, b) => rankOf(a.slot) - rankOf(b.slot) || a.slot.localeCompare(b.slot));

/** 页底的折叠入口：整行可点 44 高、正文字，行尾 ▸／▾，不画上边线（规范「折叠入口」）；默认折起，按项目记住 */
function FootFold({ ws, slot, label, children }: { ws: string; slot: string; label: string; children: JSX.Element }): JSX.Element {
  const [open, toggle] = useFold('project-foot', `${ws}:${slot}`, false);
  const bodyId = `project-foot-${slot}-${ws}`;
  return (
    <div data-project-foot={slot}>
      <button
        type="button"
        className="project-foot-toggle"
        data-project-foot-toggle={slot}
        aria-expanded={open}
        aria-controls={open ? bodyId : undefined}
        onClick={toggle}
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 8,
          width: '100%',
          maxWidth: 'var(--measure)',
          minHeight: 'var(--hit)',
          padding: 0,
          border: 0,
          background: 'none',
          color: 'var(--ink)',
          font: 'inherit',
          fontSize: 'var(--fs-body)',
          fontWeight: 'var(--w-normal)',
          textAlign: 'left',
          cursor: 'pointer',
        }}
      >
        <span>{label}</span>
        <span aria-hidden="true">{open ? '▾' : '▸'}</span>
      </button>
      {open ? <div id={bodyId}>{children}</div> : null}
    </div>
  );
}

export function ProjectScreen(): JSX.Element {
  // 底下那页的地址：弹层开着时地址栏是 #resources 之类，项目还是原来那个（#1192，D-6）
  const hash = usePageHash();
  const { data: boardData, isDisconnected } = useBoard();
  const route = parseProjectPath(hash);
  const ws = route?.ws ?? '';
  const project = boardData?.board?.projects?.find((p) => p.id === ws);

  if (!project) {
    return (
      <section aria-label="项目页" data-project-root="">
        <h1 style={{ fontSize: 20, margin: 0 }}>{ws}</h1>
      </section>
    );
  }

  // 地址里的行有两种写法（行号和旧页面的任务编号），工单进度只认行号（#1192，D-6）
  const row = ledgerRowOf(route?.row, (project.rows ?? []).filter(isRow));

  return (
    <section
      aria-label={`项目 ${project.name}`}
      data-project-root=""
      style={{ display: 'flex', flexDirection: 'column', gap: 16, minWidth: 0, maxWidth: 1440 }}
    >
      <Head project={project} board={boardData} disconnected={isDisconnected} />
      {PROJECT_BLOCKS.filter((b) => rankOf(b.slot) < LEDGER_RANK).map(({ slot, Block }) => (
        <Block key={slot} ws={ws} disabled={isDisconnected} />
      ))}
      <Ledger project={project} board={boardData} row={row} disabled={isDisconnected} />
      {PROJECT_BLOCKS.filter((b) => rankOf(b.slot) >= LEDGER_RANK).map(({ slot, Block }) => {
        const label = FOOT_FOLDS[slot];
        const block = <Block key={slot} ws={ws} disabled={isDisconnected} />;
        return label ? (
          <FootFold key={slot} ws={ws} slot={slot} label={label}>
            {block}
          </FootFold>
        ) : (
          block
        );
      })}
    </section>
  );
}

export default ProjectScreen;
