/**
 * 「角色与模型」页一个可改角色的格子（#2676）：用谁、模型、思考档、第一备用、第二备用，都是原生下拉，改了不立即写。
 * 分风险的角色一档一组。选项全部来自接口，不写死任何模型 ID 或 agent 名。
 * #2677：每组格子下面一行写此刻会用谁，说的是表里现在的样子，不跟着没应用的改动变。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { ReactNode } from 'react';
import type { AgentInfo, NowChoice, NowRole } from '../../api/gen/endpoints/roles';
import { spaceText } from '../../model/text';
import { Text } from '../../parts/Text';
import { CHECKING_TEXT, REVIEW_AVOID_TEXT, nowLine } from './nowLine';
import {
  buildAgentOptions,
  buildEffortOptions,
  buildModelOptions,
  displayModel,
  effortLabel,
  type RoleRowView,
  type SelectOption,
} from './roleView';
import { changedCells, startCells, type CellKey, type RoleGroup } from './rolesDraft';
import type { RolesDraftState } from './useRolesDraft';

const CELL_NAMES: Readonly<Record<CellKey, string>> = {
  agent: '用谁',
  model: '模型',
  effort: '思考档',
  fallback1: '第一备用',
  fallback2: '第二备用',
};

const TEST_IDS: Readonly<Record<CellKey, string>> = {
  agent: 'roles-agent',
  model: 'roles-model',
  effort: 'roles-effort',
  fallback1: 'roles-fallback-1',
  fallback2: 'roles-fallback-2',
};

/** 选项里没有的值（表里现在的、不另选时的）补在最前面，选了别的还能选回来 */
function withValues(options: readonly SelectOption[], values: readonly string[], show: (value: string) => string): SelectOption[] {
  const extra = [...new Set(values)].filter((value) => !options.some((o) => o.value === value));
  return [...extra.map((value) => ({ value, display: show(value) })), ...options];
}

function Cell({ field, children }: { field: CellKey; children: ReactNode }) {
  return (
    <div className={`roles-cell roles-cell--${field}`}>
      <Text className="roles-cell__name">{CELL_NAMES[field]}</Text>
      {children}
    </div>
  );
}

interface Tables {
  agents: Readonly<Record<string, AgentInfo>>;
  modelOptions: Readonly<Record<string, string[]>>;
  draft: RolesDraftState;
  disabled: boolean;
}

/** 这一组此刻会用谁；评审那句按表算不出来，只说明一句 */
function NowLine({ choice, checking, review }: { choice: NowChoice | undefined; checking: boolean; review: boolean }) {
  if (checking) {
    return (
      <p className="roles-now" data-testid="roles-now">
        <Text>{CHECKING_TEXT}</Text>
      </p>
    );
  }
  if (!choice) return null;
  const line = nowLine(choice);
  return (
    <>
      <p className={`roles-now${line.amber ? ' roles-now--amber' : ''}`} data-testid="roles-now">
        <Text>{line.text}</Text>
      </p>
      {review && !choice.dormant && (
        <p className="roles-now">
          <Text>{REVIEW_AVOID_TEXT}</Text>
        </p>
      )}
    </>
  );
}

interface GroupProps extends Tables {
  group: RoleGroup;
  roleZh: string;
  now: NowRole | undefined;
  checking: boolean;
}

function GroupCellsView({ group, roleZh, agents, modelOptions, draft, disabled, now, checking }: GroupProps) {
  const cells = draft.cells(group);
  const start = startCells(group.base, cells, agents);
  const changed = changedCells(group.base, cells);
  const prefix = group.caption ? `${roleZh} ${group.caption}` : roleZh;
  const labelOf = (field: CellKey) => `${prefix} ${CELL_NAMES[field]}${changed.includes(field) ? '，已改' : ''}`;

  const agentOptions = buildAgentOptions(agents);
  const effortOptions = buildEffortOptions(cells.agent, agents);
  const backupOptions: SelectOption[] = [{ value: '', display: '不用' }, ...agentOptions];

  const select = (field: CellKey, options: readonly SelectOption[]) => (
    <Cell field={field}>
      <select
        className={`roles-select${changed.includes(field) ? ' roles-select--changed' : ''}`}
        data-testid={TEST_IDS[field]}
        aria-label={labelOf(field)}
        value={cells[field]}
        disabled={disabled}
        onChange={(e) => draft.edit(group, field, e.target.value)}
      >
        {options.map((opt) => (
          <option key={opt.value} value={opt.value}>{spaceText(opt.display)}</option>
        ))}
      </select>
    </Cell>
  );

  return (
    <div className="roles-cells">
      {select('agent', withValues(agentOptions, [group.base.agent], (v) => (v && v !== 'none' ? v : '默认')))}
      {select('model', withValues(buildModelOptions(cells.agent, group.kind, agents, modelOptions), [start.model, cells.model], displayModel))}
      {effortOptions.length > 0 ? (
        select('effort', withValues(effortOptions, [start.effort, cells.effort], (v) => effortLabel(v) || '默认'))
      ) : (
        <Cell field="effort">
          <span
            className={`roles-effort-text${changed.includes('effort') ? ' roles-effort-text--changed' : ''}`}
            role="group"
            aria-label={labelOf('effort')}
          >
            <Text>{effortLabel(cells.effort) || '默认'}</Text>
          </span>
        </Cell>
      )}
      {group.fixedFallback === null ? (
        <>
          {select('fallback1', backupOptions)}
          {select('fallback2', backupOptions)}
        </>
      ) : (
        <Text className="roles-cells__fixed">{group.fixedFallback}</Text>
      )}
      <NowLine choice={group.risk ? now?.by_risk?.[group.risk] : now} checking={checking} review={group.role === 'review'} />
    </div>
  );
}

export function RoleEditor({ row, ...tables }: Tables & { row: RoleRowView; now: NowRole | undefined; checking: boolean }) {
  const { draft, disabled } = tables;
  const groups = draft.groups.filter((group) => group.role === row.key);
  const resetting = draft.isResetting(row.key);
  const cellsProps = { ...tables, roleZh: row.roleZh, disabled: disabled || resetting };
  const title = <Text className="group-row__title roles-item__title">{row.roleZh}</Text>;
  const single = groups.length === 1 && !groups[0]?.risk ? groups[0] : undefined;

  return (
    <li className="group-row roles-item roles-item--editable" data-role-key={row.key}>
      {single ? (
        <div className="roles-line">
          {title}
          <GroupCellsView {...cellsProps} group={single} />
        </div>
      ) : (
        <>
          {title}
          <ul className="roles-risks-edit">
            {groups.map((group) => (
              <li className="roles-line" key={group.key} data-risk={group.risk}>
                <Text className="roles-line__caption">{group.caption}</Text>
                <GroupCellsView {...cellsProps} group={group} />
              </li>
            ))}
          </ul>
        </>
      )}
      {row.isLocal && (
        <div className="roles-edit-actions">
          <Text className="roles-local">本机改过</Text>
          <button type="button" className="roles-btn" disabled={disabled} onClick={() => draft.toggleReset(row.key)}>
            {resetting ? '取消恢复' : '恢复默认'}
          </button>
          {resetting && <Text className="roles-local">应用后恢复默认</Text>}
        </div>
      )}
    </li>
  );
}
