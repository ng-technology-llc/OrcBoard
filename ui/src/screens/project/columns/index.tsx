import { useState, type JSX } from 'react';
import { useBoard } from '../../../api/board';
import type { Row, Agent } from '../../../api/types';
import { Text } from '../../../parts/Text';
import { SEG_LIMIT } from '../requests/view';
import './columns.css';

export interface BlockProps {
  ws: string;
}

export interface LaneItem {
  id: string;
  title: string;
  stage?: string;
  status?: string;
  needsYou: boolean;
}

const REVIEW_STAGE_NAMES: ReadonlySet<string> = new Set([
  '评审·PR',
  '评审中',
  'PR 已开',
  'CI 运行中',
  'CI 未通过',
  '待合并',
  'CI 跑中',
  'CI 红',
]);

export function classifyRowLane(
  row: Row | Agent,
): 'you' | 'work' | 'review' | 'queue' | 'done' | 'shelf' | null {
  const rawStage: unknown = 'stage' in row ? row.stage : undefined;
  const stage = typeof rawStage === 'string' ? rawStage : '';
  const rawStatus: unknown = 'status' in row ? row.status : undefined;
  const status = typeof rawStatus === 'string' ? rawStatus : '';
  const needsYou = 'needs_you' in row ? Boolean(row.needs_you) : false;
  const shelved = 'shelved' in row ? Boolean(row.shelved) : false;

  if (needsYou || stage === '待你处理' || stage === '待你决定' || stage === '等你') { // copy-ok: 兼容旧数据阶段值
    return 'you';
  }
  if (shelved) {
    return 'shelf';
  }
  if (
    status === 'done' ||
    stage === '完成' ||
    stage === '已完成' ||
    stage === '已关闭' ||
    stage === '已合并'
  ) {
    return 'done';
  }
  if (REVIEW_STAGE_NAMES.has(stage)) {
    return 'review';
  }
  if (
    status === 'queued' ||
    stage === '未开始' ||
    stage === '排队中' ||
    stage === '没人做' || // copy-ok: 兼容旧数据阶段值
    stage === '排队' ||
    status === 'idle'
  ) {
    return 'queue';
  }
  return 'work';
}

function getItemKey(row: Row | Agent, index: number): string {
  if ('id' in row && typeof row.id === 'string' && row.id.length > 0) {
    return row.id;
  }
  if ('pane' in row && typeof row.pane === 'string' && row.pane.length > 0) {
    return row.pane;
  }
  return `task-${index}`;
}

function getItemTitle(row: Row | Agent): string {
  if (typeof row.title === 'string' && row.title.length > 0) {
    return row.title;
  }
  if ('name' in row && typeof row.name === 'string' && row.name.length > 0) {
    return row.name;
  }
  return '';
}

/**
 * 一栏里的事项：只露上限条数，其余收进「其余 N 项 ▸」，点开在原位全列、按钮变「收起」，焦点留在按钮上
 * （规范「清单四层」，#1656）。
 */
function StageItems({ items }: { items: LaneItem[] }): JSX.Element {
  const [all, setAll] = useState(false);
  const shown = all ? items : items.slice(0, SEG_LIMIT);
  const rest = items.length - SEG_LIMIT;
  return (
    <>
      {shown.map((item) => (
        <div className="task" data-key={item.id} key={item.id}>
          <div className="tl-t">
            <Text>{item.title}</Text>
          </div>
        </div>
      ))}
      {rest > 0 ? (
        <button
          type="button"
          className="stage-more"
          data-stage-more=""
          aria-expanded={all}
          onClick={(e) => {
            // WebKit 点按钮不给它焦点：手动放回来，展开、收起后焦点都留在这个按钮上
            e.currentTarget.focus();
            setAll((v) => !v);
          }}
        >
          {all ? '收起' : `其余 ${rest} 项`}
        </button>
      ) : null}
    </>
  );
}

const FALLBACK_STAGE_SECTIONS = [
  { key: 'you', heading: '待你处理' },
  { key: 'work', heading: '进行中' },
  { key: 'review', heading: '评审·PR' },
  { key: 'queue', heading: '排队中' },
  { key: 'done', heading: '完成' },
] as const;

export function Block(props: BlockProps): JSX.Element | null {
  const { ws } = props;
  const { data: boardData, isDisconnected } = useBoard();

  const project = boardData?.board?.projects?.find((p) => p.id === ws);
  if (!project) {
    return null;
  }

  const buckets: {
    you: LaneItem[];
    work: LaneItem[];
    review: LaneItem[];
    queue: LaneItem[];
    done: LaneItem[];
    shelf: LaneItem[];
  } = {
    you: [],
    work: [],
    review: [],
    queue: [],
    done: [],
    shelf: [],
  };

  const rows = project.rows || [];
  for (let i = 0; i < rows.length; i++) {
    const r = rows[i];
    if (!r) continue;
    const lane = classifyRowLane(r);
    if (lane) {
      buckets[lane].push({
        id: getItemKey(r, i),
        title: getItemTitle(r),
        stage: 'stage' in r && typeof r.stage === 'string' ? r.stage : undefined,
        status: typeof r.status === 'string' ? r.status : undefined,
        needsYou: Boolean(r.needs_you),
      });
    }
  }

  const hasGlance = Boolean(project.glance);
  const containerClass = isDisconnected
    ? 'project-columns link-lost'
    : 'project-columns';

  if (hasGlance) {
    const unticketedRows: LaneItem[] = [];
    for (let i = 0; i < rows.length; i++) {
      const r = rows[i];
      if (!r) continue;
      if ('unticketed' in r && Boolean(r.unticketed)) {
        unticketedRows.push({
          id: getItemKey(r, i),
          title: getItemTitle(r),
          stage: 'stage' in r && typeof r.stage === 'string' ? r.stage : undefined,
          status: typeof r.status === 'string' ? r.status : undefined,
          needsYou: Boolean(r.needs_you),
        });
      }
    }

    return (
      <div className={containerClass} data-component="project-columns">
        {buckets.you.length > 0 && (
          <section className="stage you card" data-stage="you">
            <div className="stage-h">
              <h3 className="heading">待你处理</h3>
            </div>
            <div className="stage-body">
              <StageItems items={buckets.you} />
            </div>
          </section>
        )}
        <section className="stage unticketed card" data-stage="unticketed">
          <div className="stage-h">
            <h3 className="heading">未建工单的事项</h3>
          </div>
          <div className="stage-body">
            {unticketedRows.length === 0 ? (
              <div className="none">无</div>
            ) : (
              <StageItems items={unticketedRows} />
            )}
          </div>
        </section>
      </div>
    );
  }

  return (
    <div className={containerClass} data-component="project-columns">
      {FALLBACK_STAGE_SECTIONS.map((section) => {
        const items = buckets[section.key];
        if (items.length === 0) {
          return null;
        }

        return (
          <section
            className={`stage ${section.key} card`}
            data-stage={section.key}
            key={section.key}
          >
            <div className="stage-h">
              <h3 className="heading">{section.heading}</h3>
            </div>
            <div className="stage-body">
              <StageItems items={items} />
            </div>
          </section>
        );
      })}
      {buckets.shelf.length > 0 && (
        <section className="stage shelf card" data-stage="shelf" key="shelf">
          <div className="stage-h">
            <h3 className="heading">搁置 · 超过 12 小时未处理</h3>
          </div>
          <div className="stage-body">
            <StageItems items={buckets.shelf} />
          </div>
        </section>
      )}
    </div>
  );
}

export default Block;
